#!/usr/bin/env python3
"""Show CPU and memory per Claude Code session, and give each session its own
row in KDE System Monitor.

  sessiontop [top] [--once]     live table with the busiest commands
  sessiontop group [--only ID]  move sessions into per-session scopes, once
  sessiontop watch              same, repeated every 5 s (the service)
  sessiontop ungroup            move processes back to a terminal's scope
  sessiontop service install    run `watch` as a systemd user service
  sessiontop service remove     stop the service and ungroup

CPU is per thread (100% = one thread). Commands that start and finish between
two samples are not counted.
"""
import collections
import glob
import json
import os
import re
import select
import shutil
import subprocess
import sys
import termios
import time
import tty

HZ = os.sysconf("SC_CLK_TCK")
SLICE = "app-claude.slice"
CONFIG = os.path.expanduser(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude")
# Scopes that terminals create. Only processes found in these, or already in
# our own slice, are ever moved. Only Ghostty has been tested.
TERMINALS = ("app-ghostty-", "app-com.mitchellh.ghostty", "app-org.kde.konsole",
             "app-org.kde.yakuake", "app-kitty", "app-Alacritty", "app-org.wezfurlong",
             "app-foot", "vte-spawn-", "ptyxis-spawn-", "tmux-spawn-")
# Where each moved process came from, so that ungroup can put it back.
ORIGINS = os.path.join(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}",
                       "sessiontop-origins.json")


def read(path):
    try:
        with open(path, "rb") as f:
            return f.read().decode(errors="replace")
    except OSError:
        return ""


def processes():
    out = {}
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        stat = read(f"/proc/{d}/stat")
        if not stat:
            continue
        rest = stat[stat.rindex(")") + 2:].split()
        out[int(d)] = {
            "ppid": int(rest[1]),
            "ticks": int(rest[11]) + int(rest[12]),
            "start": rest[19],
            "comm": stat[stat.index("(") + 1:stat.rindex(")")],
            "argv": read(f"/proc/{d}/cmdline").rstrip("\0").split("\0"),
            "cgroup": read(f"/proc/{d}/cgroup").strip().split("::")[-1],
        }
    return out


def sessions(procs):
    found = {}
    for path in glob.glob(os.path.join(CONFIG, "sessions", "*.json")):
        try:
            s = json.loads(read(path))
            pid = int(s["pid"])
        except (ValueError, KeyError, TypeError):
            continue
        p = procs.get(pid)
        # A reused PID must not be mistaken for the session.
        if not p or str(s.get("procStart", p["start"])) != p["start"]:
            continue
        found[pid] = {"id": s.get("jobId") or str(s.get("sessionId", pid))[:8],
                      "sid": s.get("sessionId"),
                      "name": str(s.get("name") or str(s.get("sessionId", pid))[:8])}
    return found


def is_plumbing(p):
    line = " ".join(p["argv"])
    return "claude" in line and re.search(r"\b(daemon run|bg-pty-host|bg-spare)\b", line)


def owners(procs, sess):
    """Map each PID to the PID of the session it belongs to."""
    by_sid = {s["sid"]: pid for pid, s in sess.items() if s["sid"]}
    owner = {}
    for pid, p in procs.items():
        cur, seen = pid, set()
        while cur in procs and cur not in seen:
            if cur in sess:
                owner[pid] = cur
                break
            seen.add(cur)
            cur = procs[cur]["ppid"]
        else:
            # Detached processes lose their parent but keep the environment.
            if not is_plumbing(p):
                m = re.search(r"(?:^|\0)CLAUDE_CODE_SESSION_ID=([^\0]+)",
                              read(f"/proc/{pid}/environ"))
                if m and m.group(1) in by_sid:
                    owner[pid] = by_sid[m.group(1)]
    # The terminal host that wraps a background session belongs to it too.
    for pid in sess:
        parent = procs[pid]["ppid"]
        if parent in procs and "bg-pty-host" in " ".join(procs[parent]["argv"]):
            owner[parent] = pid
    return owner


def leaf(cgroup):
    return cgroup.rsplit("/", 1)[-1]


def grouped(cgroup):
    return f"/{SLICE}/" in cgroup


def in_terminal(cgroup):
    return leaf(cgroup).startswith(TERMINALS)


def load_origins():
    try:
        return json.loads(read(ORIGINS))
    except ValueError:
        return {}


def escape(name):
    """systemd unit escaping; System Monitor decodes it back for the row label."""
    name = name.replace("\\", "/").encode("ascii", "replace").decode()[:60]
    return "".join(c if c.isalnum() or c in "_.:" else f"\\x{ord(c):02x}" for c in name)


def systemd(method, signature, *args, quiet=False):
    r = subprocess.run(
        ["busctl", "--user", "call", "org.freedesktop.systemd1",
         "/org/freedesktop/systemd1", "org.freedesktop.systemd1.Manager",
         method, signature, *map(str, args)],
        capture_output=True, text=True)
    if r.returncode and not quiet:
        print(f"{method} {args[0]}: {r.stderr.strip()}", file=sys.stderr)
    return r.returncode == 0


def attach(cgroup, pids):
    """Move PIDs into an existing group.

    systemd refuses this for scopes without Delegate=, but the files belong to
    the user, so write them directly. Returns how many moved.
    """
    moved = 0
    for pid in pids:
        try:
            with open(f"/sys/fs/cgroup{cgroup}/cgroup.procs", "w") as f:
                f.write(str(pid))
            moved += 1
        except ProcessLookupError:
            pass  # exited in the meantime
        except OSError as e:
            print(f"cannot move {pid} to {leaf(cgroup)}: {e}", file=sys.stderr)
    return moved


def group(only=None):
    procs = processes()
    sess = sessions(procs)
    wanted = collections.defaultdict(list)
    for pid, sp in owners(procs, sess).items():
        s = sess[sp]
        if only and s["id"] != only:
            continue
        unit = f"app-claude-{escape('Claude: ' + s['name'])}-{s['id']}.scope"
        here = leaf(procs[pid]["cgroup"])
        if here != unit and (grouped(procs[pid]["cgroup"]) or in_terminal(procs[pid]["cgroup"])):
            wanted[unit].append(pid)
    if sess and not wanted and not only and not any(grouped(p["cgroup"]) for p in procs.values()):
        note("no session is running in a supported terminal; nothing to group")
    live = {leaf(p["cgroup"]): p["cgroup"] for p in procs.values() if grouped(p["cgroup"])}
    origins = {k: v for k, v in load_origins().items()
               if procs.get(int(k), {}).get("start") == v[0]}
    for unit, pids in wanted.items():
        pids = [p for p in pids if os.path.exists(f"/proc/{p}")]
        if not pids:
            continue
        for pid in pids:
            if in_terminal(procs[pid]["cgroup"]):
                origins[str(pid)] = [procs[pid]["start"], procs[pid]["cgroup"]]
        if unit in live:
            ok = attach(live[unit], pids)
        else:
            args = ["PIDs", "au", len(pids), *pids, "Slice", "s", SLICE,
                    "CollectMode", "s", "inactive-or-failed"]
            # OOMPolicy on scopes needs systemd 253; without it, one OOM-killed
            # child takes the session with it.
            ok = (systemd("StartTransientUnit", "ssa(sv)a(sa(sv))", unit, "fail", 4,
                          *args, "OOMPolicy", "s", "continue", 0, quiet=True)
                  or systemd("StartTransientUnit", "ssa(sv)a(sa(sv))", unit, "fail", 3,
                             *args, 0))
        if ok:
            print(f"moved {len(pids)} processes into {unit}", flush=True)
    try:
        with open(ORIGINS, "w") as f:
            json.dump(origins, f)
    except OSError as e:
        note(f"cannot write {ORIGINS}: {e}")


def note(text, seen=set()):
    """Print a message once, however often the service repeats itself."""
    if text not in seen:
        seen.add(text)
        print(text, file=sys.stderr, flush=True)


def ungroup():
    procs = processes()
    origins = load_origins()
    exists = lambda cg: os.path.isdir(f"/sys/fs/cgroup{cg}")
    recorded = [v[1] for v in origins.values() if exists(v[1])]
    others = sorted(p["cgroup"] for p in procs.values() if in_terminal(p["cgroup"]))
    fallback = next(iter(recorded + others), None)
    targets = collections.defaultdict(list)
    for pid, p in procs.items():
        if not grouped(p["cgroup"]):
            continue
        # A process born inside the group goes where its nearest ancestor came from.
        cur, target = pid, None
        while cur in procs and not target:
            v = origins.get(str(cur))
            if v and v[0] == procs[cur]["start"] and exists(v[1]):
                target = v[1]
            cur = procs[cur]["ppid"]
        targets[target or fallback].append(pid)
    if not targets:
        print("nothing is grouped")
    for target, pids in targets.items():
        if not target:
            sys.exit("no terminal scope left to move processes to; "
                     "the groups disappear when their sessions end")
        print(f"moved {attach(target, pids)} processes back to {leaf(target)}")


def tidy(text):
    text = re.sub(r"\S*/\.claude/jobs/\w+/tmp/", "tmp/", text)
    text = re.sub(r"\S*/\.claude/worktrees/([^/\s]+)/", r"wt:\1/", text)
    return text.replace(os.path.expanduser("~") + "/", "~/")


def full(argv):
    """The whole command on one line, with only the home prefixes shortened."""
    line = " ".join(argv)
    m = re.search(r"eval '(.*)' < /dev/null", line, re.S)
    return " ".join(tidy("shell: " + m.group(1) if m else line).split())


def base(word):
    """Reduce a path argument to its last part."""
    if "/" not in word or " " in word or "://" in word:
        return word
    return os.path.basename(word.rstrip("/")) or word


def summary(argv):
    """(program, details): what is running, without the paths."""
    words = [w for w in argv if w]
    if not words:
        return "", ""
    if "eval '" in " ".join(words):
        return "shell", full(argv)[len("shell: "):]
    prog, rest = os.path.basename(words[0]), words[1:]
    if prog == "timeout":
        args = rest
        while args and args[0].startswith("-"):
            args = args[2 if args[0] in ("-k", "-s", "--kill-after", "--signal") else 1:]
        if len(args) > 1:
            return summary(args[1:])
    if re.fullmatch(r"python[\d.]*", prog):
        while rest and re.fullmatch(r"-[IuBOsSE]+", rest[0]):
            rest = rest[1:]
        if rest[:1] == ["-m"] and len(rest) > 1:
            prog, rest = rest[1], rest[2:]
        elif rest[:1] == ["-c"]:
            return prog, "inline code: " + " ".join(" ".join(rest[1:]).split())
        elif rest:
            prog, rest = base(rest[0]), rest[1:]
    if prog == "pytest":
        files = [re.sub(r"^test_|\.py$", "", base(w)) for w in rest if ".py" in w]
        if files:
            more = f"  +{len(files) - 3} more" if len(files) > 3 else ""
            return prog, f"{len(files)} files: {', '.join(files[:3])}{more}"
    if prog in ("ugrep", "grep", "rg", "bfs", "find"):
        rest = [w for w in rest if not w.startswith("--")]
    return prog, " ".join(" ".join(base(w) for w in rest).split())


def memory(pid):
    m = re.search(r"^Pss:\s+(\d+)", read(f"/proc/{pid}/smaps_rollup"), re.M)
    return int(m.group(1)) if m else 0


def age(seconds):
    s = int(seconds)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m {s % 60:02}s"
    if s < 86400:
        return f"{s // 3600}h {s % 3600 // 60:02}m"
    return f"{s // 86400}d {s % 86400 // 3600:02}h"


def agent_task(tree, cache={}):
    """The task a sub-agent was given, if this worktree was made for one."""
    if tree not in cache:
        cache[tree] = None
        for path in glob.glob(os.path.join(CONFIG, "projects", "*", "*", "subagents", "*.meta.json")):
            try:
                meta = json.loads(read(path))
                if os.path.basename(meta["worktreePath"]) == tree:
                    cache[tree] = meta["description"]
                    break
            except (ValueError, KeyError, TypeError):
                continue
    return cache[tree]


def collect(before, after, seconds):
    """One entry per session: totals and its commands."""
    sess = sessions(after)
    owner = owners(after, sess)
    uptime = float(read("/proc/uptime").split()[0])
    rows = {}
    for pid, p in after.items():
        if pid == os.getpid():
            continue
        if pid in owner:
            key, name = owner[pid], sess[owner[pid]]["name"]
        elif any(os.path.basename(a) in ("codex", "codex.js") for a in p["argv"][:2]):
            key, name = "codex", "Codex (all sessions)"
        elif in_terminal(p["cgroup"]):
            key, name = "other", "other terminal work"
        else:
            continue
        old = before.get(pid)
        cpu = (p["ticks"] - old["ticks"]) / HZ / seconds * 100 if old and old["start"] == p["start"] else 0
        mem = memory(pid)
        running = uptime - int(p["start"]) / HZ
        row = rows.setdefault(key, {"name": name, "cpu": 0, "mem": 0, "n": 0, "age": 0, "cmds": {}})
        line = full(p["argv"]) or p["comm"]
        try:
            cwd = os.readlink(f"/proc/{pid}/cwd")
        except OSError:  # zombie, or exited during the scan
            cwd = ""
        tree = re.search(r"/\.claude/worktrees/([^/]+)", cwd)
        tree = tree.group(1) if tree else ""
        if tree:
            task = agent_task(tree)
            tree = f"agent: {task}" if task else tree
            tree = tree if len(tree) <= 40 else tree[:39] + "…"
        cmd = row["cmds"].setdefault((line, tree), {
            "full": line, "short": summary(p["argv"]), "tree": tree,
            "cpu": 0, "mem": 0, "n": 0, "age": 0})
        for target in (row, cmd):
            target["cpu"] += cpu
            target["mem"] += mem
            target["n"] += 1
            target["age"] = max(target["age"], running)
    return sorted(rows.values(), key=lambda r: (-r["cpu"], -r["mem"]))


BOLD, DIM, RED, GREEN, YELLOW, BLUE, CYAN = "1", "2", "31", "32", "33", "34", "36"


def gauge(fraction, width):
    """A bar as (text, style) pieces; the colour follows how full it is."""
    fraction = max(0.0, min(1.0, fraction))
    eighths = round(fraction * width * 8)
    bar = "█" * (eighths // 8) + (" ▏▎▍▌▋▊▉"[eighths % 8] if eighths % 8 else "")
    colour = RED if fraction >= 0.6 else YELLOW if fraction >= 0.25 else GREEN
    return [(bar, colour), ("·" * (width - len(bar)), DIM)]


def clip(pieces, width, colour):
    out, used = "", 0
    for text, style in pieces:
        text = "".join(c if c.isprintable() else " " for c in text)[:max(0, width - used)]
        used += len(text)
        out += f"\033[{style}m{text}\033[0m" if colour and style and text else text
    return out


def render(rows, width, shift=0, show_full=False):
    """Lines of (text, style) pieces."""
    cores = os.cpu_count()
    total = int(re.search(r"MemTotal:\s+(\d+)", read("/proc/meminfo")).group(1))
    bar = 20 if width >= 100 else 10
    lines = []
    quiet = []
    for r in rows:
        busy = sorted((c for c in r["cmds"].values() if c["cpu"] >= 5), key=lambda c: -c["cpu"])
        if not busy and r["cpu"] < 10:
            quiet.append(r)
            continue
        lines.append([("▌ ", CYAN), (r["name"], BOLD),
                      (f"   {r['n']} processes · up {age(r['age'])}", DIM)])
        cpu_part = [("  CPU ", DIM), *gauge(r["cpu"] / (cores * 100), bar),
                    (f" {r['cpu'] / 100:4.1f} of {cores} threads", "")]
        mem_part = [("  MEM ", DIM), *gauge(r["mem"] / total, bar),
                    (f" {r['mem'] / 1048576:.2f} GB", "")]
        lines.extend([cpu_part, mem_part] if width < 80 else [cpu_part + [("  ", "")] + mem_part])
        if busy:
            lines.append([(f"    {'CPU':>5}  {'RUNNING':>8}  COMMAND", DIM)])
        for c in busy[:5]:
            prog, detail = c["short"]
            count = f"{c['n']}× " if c["n"] > 1 else ""
            tree = f"[{c['tree']}] " if c["tree"] else ""
            head = [(f"    {c['cpu']:4.0f}%  ", YELLOW if c["cpu"] >= 100 else ""),
                    (f"{age(c['age']):>8}  ", DIM)]
            if show_full:
                lines.append(head + [(count, BOLD), (c["full"][shift:], "")])
            else:
                text = f"{detail}"[shift:]
                lines.append(head + [(count, BOLD), (tree, BLUE), (prog + "  ", f"{BOLD};{CYAN}"),
                                     (text, "")])
        if len(busy) > 5:
            lines.append([(f"    … {len(busy) - 5} more busy commands", DIM)])
        lines.append([("─" * width, DIM)])
        lines.append([])
    if not rows:
        lines.append([(f"no running Claude Code sessions found in {CONFIG}", "")])
    if quiet:
        lines.append([("Quiet", BOLD)])
        for r in quiet:
            lines.append([(f"  {r['name'][:44]:<44}", ""),
                          (f" {r['cpu']:3.0f}%  {r['mem'] / 1048576:5.2f} GB  up {age(r['age'])}", DIM)])
    return lines


def top(once):
    colour = sys.stdout.isatty() and "NO_COLOR" not in os.environ
    before, then = processes(), time.monotonic()
    time.sleep(1)
    after, now = processes(), time.monotonic()
    rows = collect(before, after, now - then)
    if once or not (sys.stdin.isatty() and sys.stdout.isatty()):
        width = os.get_terminal_size().columns if sys.stdout.isatty() else 120
        print("\n".join(clip(line, width, colour) for line in render(rows, width)))
        return
    saved = termios.tcgetattr(0)
    shift = scroll = 0
    show_full = False
    try:
        tty.setcbreak(0)
        # alternate screen, hidden cursor, no line wrapping
        sys.stdout.write("\033[?1049h\033[?25l\033[?7l")
        while True:
            width, height = os.get_terminal_size()
            lines = render(rows, width, shift, show_full)
            room = max(1, height - 1)
            scroll = max(0, min(scroll, len(lines) - room))
            shown = [clip(line, width, colour) for line in lines[scroll:scroll + room]]
            shown += [""] * (room - len(shown))
            keys = (f" ←→ scroll commands{f' (+{shift})' if shift else ''}   ↑↓ scroll list"
                    f"   f {'short' if show_full else 'full'} commands   q quit")
            shown.append(clip([(keys, DIM)], width, colour))
            sys.stdout.write("\033[H" + "\n".join(x + "\033[K" for x in shown))
            sys.stdout.flush()
            if select.select([0], [], [], max(0, now + 3 - time.monotonic()))[0]:
                key = os.read(0, 32).decode(errors="ignore")
                if key in ("q", "Q", "\033"):
                    return
                if key == "f":
                    show_full, shift = not show_full, 0
                elif key == "0":
                    shift = scroll = 0
                else:
                    shift = max(0, shift + 20 * (key.count("\033[C") - key.count("\033[D")
                                                 + key.count("l") - key.count("h")))
                    scroll += (key.count("\033[B") - key.count("\033[A") + key.count("j") - key.count("k")
                               + room * (key.count("\033[6~") - key.count("\033[5~")))
            if time.monotonic() >= now + 3:
                before, then = after, now
                after, now = processes(), time.monotonic()
                rows = collect(before, after, now - then)
    except KeyboardInterrupt:
        pass
    finally:
        sys.stdout.write("\033[?7h\033[?25h\033[?1049l")
        termios.tcsetattr(0, termios.TCSADRAIN, saved)


UNIT = os.path.join(os.path.expanduser(os.environ.get("XDG_CONFIG_HOME") or "~/.config"),
                    "systemd", "user", "sessiontop.service")


def systemctl(*args):
    return subprocess.run(["systemctl", "--user", *args]).returncode == 0


def service(action):
    if action not in ("install", "remove"):
        sys.exit(__doc__)
    if not shutil.which("systemctl") or subprocess.run(
            ["systemctl", "--user", "show-environment"], capture_output=True).returncode:
        sys.exit("no systemd user session, so there is no service to manage")
    if action == "remove":
        if os.path.exists(UNIT):
            systemctl("disable", "--now", "sessiontop.service")
            os.remove(UNIT)
            systemctl("daemon-reload")
        ungroup()
        return
    path = os.path.abspath(shutil.which(sys.argv[0]) or sys.argv[0])
    if any(x in os.path.realpath(path) for x in ("/.cache/", "/archive-v0/")):
        sys.exit("this is a temporary copy (uvx or pipx run); install it first")
    if not os.access(path, os.X_OK):
        sys.exit(f"{path} is not executable; install it first")
    command = path.replace("%", "%%")
    os.makedirs(os.path.dirname(UNIT), exist_ok=True)
    with open(UNIT, "w") as f:
        f.write(f"""[Unit]
Description=sessiontop: a System Monitor row for each Claude Code session
StartLimitIntervalSec=300
StartLimitBurst=5

[Service]
ExecStart="{command}" watch
Restart=on-failure
RestartSec=10

[Install]
WantedBy=default.target
""")
    if not (systemctl("daemon-reload") and systemctl("enable", "sessiontop.service")
            and systemctl("restart", "sessiontop.service")):
        sys.exit("could not start the service")
    print(f"service running: {path} watch")


def main():
    args = sys.argv[1:]
    if "-h" in args or "--help" in args:
        print(__doc__)
        return
    mode = args.pop(0) if args and not args[0].startswith("-") else "top"
    once = mode == "top" and args == ["--once"]
    only = args[1] if mode == "group" and len(args) == 2 and args[0] == "--only" else None
    action = args[0] if mode == "service" and len(args) == 1 else None
    if args and not (once or only or action):
        sys.exit(__doc__)
    try:
        if mode == "top":
            top(once)
        elif mode == "group":
            group(only)
        elif mode == "watch":
            while True:
                group()
                time.sleep(5)
        elif mode == "service":
            service(action)
        elif mode == "ungroup":
            ungroup()
        else:
            sys.exit(__doc__)
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
