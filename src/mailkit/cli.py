"""mailkit — terminal mail with a sealed local mirror per account.

One command, subcommands below; `mailkit <cmd> --help` on each.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
from datetime import datetime

from . import aerc, agent, index, mirror, outbox, seal, secrets, send
from .config import ConfigError, Instance, load
from .util import MailkitError, log

DESCRIPTION = """\
Terminal mail with a local mirror per account (mbsync + notmuch), each mirror
sealed on its own (gocryptfs, own passphrase, own index), credentials from the
desktop keyring (KeePassXC over the Secret Service): an unlocked database is the
switch that lets sync, send and mounts happen; a locked one stops them all.

Accounts come from one TOML file: $MAILKIT_CONFIG, else
~/.config/mailkit/config.toml.
"""

EPILOG = """\
typical session:
  mailkit open all          mount the mirrors (passphrases from the keyring)
  mailkit sync              mbsync + notmuch new + tag rules, on what is open
  mailkit nm <acct> search tag:unread
  mailkit draft new <acct> < message.mml
  mailkit send <id>         or: mailkit draft approve <id>; mailkit send --approved all
  mailkit close             unmount, verified

agents processing mail (state of their own, apart from unread):
  mailkit agent --help      pending, next, read, show, done, unsee…
"""


AGENT_HELP = """\
For an agent that processes the mail every day and must not miss any. Its own
state per message, in a ledger inside each store — not `unread`, which is the
person's, and nothing on the server:

  pending ─ next/read ─▶ seen ─ done ─▶ done        unsee: back to pending

`next` and `read` mark seen what they print; `show` marks nothing. A thread
is processed when `agent done` closes it ([agent] pending = "undone", the
default): seen only means printed, and printed is not read — a tool may cut
long output. pending = "unseen" makes seen enough. Older than [agent] since is
never pending.

the daily sweep:
  mailkit agent pending              what is left, one line per thread
  mailkit agent next -n 5            up to 5 new threads, whole; marks them seen
                                     (last line ==== END …; missing = cut: unsee --last)
  mailkit agent read id:<msgid>      one thread; marks its new mail seen
  mailkit agent done --thread id:<msgid>   once it is in the report
  mailkit agent show id:<msgid>      any thread as context; marks nothing
  mailkit agent attach id:<msgid> 2 /tmp/out/

[answered …] is confirmed by the headers (same thread, or a reply to it from
another account); [answered? …] only means we wrote to that sender later.

Add --json for a stable document (schema 1): what scripts should parse.
"""


def _inst() -> Instance:
    return load()


# ---------------------------------------------------------------- verbs

def cmd_live(args) -> int:
    inst = _inst()
    accts = inst.select(args.account or "all")
    return aerc.run(inst, [a.handle for a in accts])


def cmd_archive(args) -> int:
    inst = _inst()
    accts = inst.select(args.account)
    opened = []
    try:
        for a in accts:
            if seal.open_(a):
                opened.append(a)
        for a in accts:
            try:
                mirror.sync(a)
            except MailkitError as e:
                log(f"mailkit: {e} — opening what is there")
        return aerc.run(inst, [f"archive-{a.handle}" for a in accts])
    finally:
        # Close only what this command opened: an `open` done by hand before
        # is the user's session, not ours to end.
        for a in opened:
            seal.close(a)


def cmd_open(args) -> int:
    for a in _inst().select(args.account):
        seal.open_(a)
    return 0


def cmd_close(args) -> int:
    ok = True
    for a in _inst().select(args.account or "all"):
        ok = seal.close(a) and ok
    return 0 if ok else 1


def cmd_status(args) -> int:
    inst = _inst()
    rows = []
    inside = seal.in_paddock()
    for a in inst.accounts.values():
        st = seal.state(a)
        if st == seal.OPEN and inside:
            seal.require_open(a)  # makes the tree of a store the host just opened
        drafts = len(outbox.entries(a)) if st in (seal.OPEN, seal.PLAIN) else None
        if drafts is not None:
            _warn_dateless(a)
        if st == seal.UNINIT or (st == seal.CLOSED and inside):
            size = "-"  # in a paddock the cipher directory stays on the host
        else:
            size = seal.du(a.mountpoint if inside or not a.seal else a.cipher_dir)
        rows.append({"account": a.handle, "address": a.address, "state": st, "size": size,
                     "drafts": drafts, "keyring": a.keyring, "store": str(a.mountpoint)})
    if args.json:
        print(json.dumps({"instance": inst.name, "config": str(inst.config_path),
                          "send_policy": inst.send_policy, "accounts": rows}, indent=2))
        return 0
    print(f"instance {inst.name} · {inst.config_path} · send_policy={inst.send_policy}")
    print(f"{'ACCOUNT':<16} {'ADDRESS':<36} {'STATE':<7} {'SIZE':<6} {'DRAFTS':<6} KEYRING")
    for r in rows:
        d = "-" if r["drafts"] is None else str(r["drafts"])
        print(f"{r['account']:<16} {r['address']:<36} {r['state']:<7} {r['size']:<6} {d:<6} {r['keyring'] or '-'}")
    return 0


def cmd_sync(args) -> int:
    inst = _inst()
    if args.account:
        accts = inst.select(args.account)
        for a in accts:
            seal.open_(a)  # naming an account is consent to open it; stays open
    else:
        accts = [a for a in inst.accounts.values() if seal.is_open(a)]
        if not accts:
            raise MailkitError("nothing is open — run: mailkit open <account|all>, or name one")
    rc = 0
    for a in accts:
        print(f"== {a.handle}")
        try:
            mirror.sync(a)
        except MailkitError as e:
            log(f"mailkit: {e}")
            rc = 1
    return rc


def cmd_index(args) -> int:
    inst = _inst()
    accts = inst.select(args.account) if args.account else [a for a in inst.accounts.values() if seal.is_open(a)]
    for a in accts:
        seal.require_open(a)
        index.update(a)
        print(f"{a.handle}: indexed")
        _warn_dateless(a)
    return 0


def _warn_dateless(a) -> None:
    n = index.dateless(a)
    if n:
        log(f"{a.handle}: {n} sent message(s) dated 1970 — indexed from a dateless "
            f"draft and never reindexed? Fix: mailkit nm {a.handle} reindex '{index.DATELESS}'")


def cmd_init(args) -> int:
    for a in _inst().select(args.account):
        seal.init(a)
    print("Back up the keyring: without its 'kind cipher' item a sealed store is unreadable.")
    return 0


def cmd_secret(args) -> int:
    a = _inst().account(args.account)
    if args.action == "get":
        print(secrets.get(a, args.kind))
    else:
        secrets.store(a, args.kind)
        print(f"stored 'mail {a.address} kind {args.kind}' in {a.keyring}")
    return 0


def cmd_keyrings(args) -> int:
    if args.check:
        # The switch, as an exit code, for timers and scripts: quiet, and no
        # Secret Service at all counts as locked.
        inst = _inst()
        if seal.in_paddock() and not args.names:
            # In a paddock the collections are the paddock's own (one, its
            # [secrets] deliver entries), never the host's databases: the
            # switch is whether every account's password can be read now.
            return 0 if all(secrets.exists(a, "password") for a in inst.accounts.values()) else 1
        want = args.names or sorted({a.keyring for a in inst.accounts.values() if a.keyring})
        try:
            state = {label: locked for _, label, locked in secrets.collections()}
        except MailkitError:
            return 1
        return 0 if want and all(n in state and not state[n] for n in want) else 1
    if args.names:
        raise MailkitError("keyrings: names go with --check")
    for _, label, locked in secrets.collections():
        print(f"{label:<28} {'locked' if locked else 'unlocked'}")
    return 0


def cmd_nm(args) -> int:
    a = _inst().account(args.account)
    seal.require_open(a)
    index.ensure(a)
    os.execvpe("notmuch", ["notmuch", *args.args], index.env(a))
    return 0  # not reached


def _print_entry(e: outbox.Entry, verb: str) -> None:
    print(f"{verb} {e.account.handle} id:{e.msgid}  [{' '.join(e.tags)}]  {e.path}")


def cmd_draft(args) -> int:
    inst = _inst()
    act = args.action
    if act == "new":
        a = inst.account(args.account)
        raw = sys.stdin.read() if args.file in (None, "-") else open(args.file, encoding="utf-8").read()
        _print_entry(outbox.new(a, raw), "draft")
    elif act == "reply":
        _print_entry(outbox.reply(inst.account(args.account), args.query, args.all), "draft")
    elif act == "forward":
        _print_entry(outbox.forward(inst.account(args.account), args.query), "draft")
    elif act == "list":
        accts = [a for a in inst.select(args.account or "all") if seal.is_open(a)]
        rows = [e for a in accts for e in outbox.entries(a)]
        if args.json:
            print(json.dumps([{"account": e.account.handle, "id": e.msgid, "tags": e.tags,
                               "path": str(e.path), "to": e.headers.get("to", ""),
                               "subject": e.headers.get("subject", "")} for e in rows], indent=2))
        else:
            for e in rows:
                flag = "approved" if "approved" in e.tags else "review" if "review" in e.tags else "-"
                print(f"{e.account.handle:<16} {flag:<9} {e.headers.get('to', '')[:34]:<34} "
                      f"{e.headers.get('subject', '')[:50]}  id:{e.msgid}")
            closed = [a.handle for a in inst.select(args.account or "all") if not seal.is_open(a)]
            if closed:
                log(f"(closed, not listed: {', '.join(closed)})")
    elif act == "replace":
        e = outbox.find(inst, args.ref)
        raw = sys.stdin.read() if args.file in (None, "-") else open(args.file, encoding="utf-8").read()
        _print_entry(outbox.replace(e, raw), "replaced")
    elif act in ("show", "path", "edit"):
        e = outbox.find(inst, args.ref)
        if act == "path":
            print(e.path)
        elif act == "edit":
            outbox.edit(e)
        else:
            text = e.path.read_bytes()
            print(f"# {e.account.handle} id:{e.msgid} [{' '.join(e.tags)}]")
            sys.stdout.write(text.decode("utf-8"))
            outbox.remember_shown(e, text)
    elif act in ("approve", "unapprove", "discard"):
        if act == "approve" and args.last:
            if args.refs or args.all is not None:
                raise MailkitError("draft approve: --last alone, without ids or --all")
            todo = [outbox.last_shown(inst)]
        elif act == "approve" and args.all is not None:
            if args.refs:
                raise MailkitError("draft approve: either ids or --all, not both")
            accts = [a for a in inst.select(args.all) if seal.is_open(a)]
            todo = [e for a in accts for e in outbox.entries(a) if "approved" not in e.tags]
            closed = [a.handle for a in inst.select(args.all) if not seal.is_open(a)]
            if closed:
                log(f"(closed, not approved: {', '.join(closed)})")
            if not todo:
                print("nothing to approve")
                return 0
        elif not args.refs:
            raise MailkitError(f"draft {act}: which draft? (ids or paths"
                               + (", --all [account] or --last" if act == "approve" else "") + ")")
        else:
            todo = [outbox.find(inst, ref) for ref in args.refs]
        for e in todo:
            if act == "approve":
                outbox.tag(e, "+approved", "-review")
            elif act == "unapprove":
                outbox.tag(e, "-approved", "+review")
            else:
                outbox.discard(e)
            print(f"{act}d {e.account.handle} id:{e.msgid}" if act != "discard"
                  else f"discarded {e.account.handle} id:{e.msgid}")
    return 0


def cmd_send(args) -> int:
    inst = _inst()
    if args.approved is not None:
        if args.refs:
            raise MailkitError("send: either ids or --approved, not both")
        accts = [a for a in inst.select(args.approved) if seal.is_open(a)]
        entries = [e for a in accts for e in outbox.entries(a) if "approved" in e.tags]
        if not entries:
            print("nothing approved to send")
            return 0
    else:
        if not args.refs:
            raise MailkitError("send: which draft? (ids or paths, or --approved <account|all>)")
        entries = [outbox.find(inst, r) for r in args.refs]
        if inst.send_policy == "approved":
            pending = [e.msgid for e in entries if "approved" not in e.tags]
            if pending:
                raise MailkitError("send_policy = approved, and these are not: "
                                   + ", ".join(pending) + " (mailkit draft approve <id>)")
    return send.send_many(entries, dry_run=args.dry_run)


def _agent_accounts(inst, sel):
    accts = inst.select(sel or "all")
    closed = [a.handle for a in accts if not seal.is_open(a)]
    if closed:
        log(f"(closed, not looked at: {', '.join(closed)})")
    if not any(seal.is_open(a) for a in accts):
        raise MailkitError("nothing is open — mailkit open <account|all>")
    return accts


def _emit_threads(inst, views, args, mark: bool, left: int | None = None) -> int:
    """Print the threads, then (read/next) mark what was new in them: after the
    output, so a crash before it leaves them pending.

    mailkit cannot know whether the reader saw it all — a harness may cut long
    output. The text ends with an END line: no END line, the output was cut
    (agent unsee --last). Truncated JSON does not parse, which says the same."""
    todo = [i for v in views for i in agent.new_ids(v)] if mark else []
    if args.json:
        print(json.dumps({"schema": agent.SCHEMA, "marks": todo, "left": left, "threads": views},
                         ensure_ascii=False, indent=2))
    else:
        for v in views:
            sys.stdout.write(agent.render(v))
        print(f"==== END: {len(views)} thread(s), {len(todo)} message(s) "
              + ("marked seen" if mark else "shown, nothing marked")
              + ("" if left is None else f" · pending left: {left} thread(s)")
              + " — no END line above this means the output was cut")
    sys.stdout.flush()
    if not mark:
        return 0
    if not todo:
        log("nothing new in these thread(s): nothing marked")
        return 0
    marked = agent.record(inst, "seen", todo)
    n = len({i for ids in marked.values() for i in ids})
    log(f"marked seen: {n} message(s) in {len(views)} thread(s) "
        f"({', '.join(f'{k}: {len(v)}' for k, v in marked.items())}) — undo: mailkit agent unsee --last")
    return 0 if n == len(set(todo)) else 1


def cmd_agent(args) -> int:
    inst = _inst()
    act = args.action
    max_body = None if getattr(args, "full", False) else getattr(args, "max_body", None)
    if act == "pending":
        items, info = agent.pending(inst, _agent_accounts(inst, args.account), args.spam)
        if args.json:
            print(json.dumps({"schema": agent.SCHEMA, **info, "threads": [it.json() for it in items]},
                             ensure_ascii=False, indent=2))
            return 0
        n = sum(len(it.ids) for it in items)
        what = "seen by an agent" if info["pending_means"] == "unseen" else "marked done by an agent"
        print(f"pending since {info['since']} (processed = {what}) · {len(items)} thread(s), {n} message(s)")
        for it in items:
            ans = it.answered
            flags = (" [spam]" if it.spam else "") + (
                "" if not ans else f" [answered {ans['date'][:10]}: {ans['how']}]" if ans["confirmed"]
                else f" [answered? {ans['date'][:10]}: wrote to sender — confirm]")
            from_ = " ".join(it.sender.split())
            print(f"{agent._iso(it.last)[:16].replace('T', ' ')}  {','.join(it.accounts):<16} "
                  f"{len(it.ids)}/{it.total:<3} {from_[:30]:<30} {it.subject[:50]}{flags}  id:{it.ids[0]}")
        if info["ignored"]:
            print(f"({info['ignored']} message(s) left out by [agent] ignore — still readable)")
        if items:
            print("next: mailkit agent next [-n N]   or: mailkit agent read id:<…>   (both mark seen)")
        return 0
    if act == "next":
        items, _ = agent.pending(inst, _agent_accounts(inst, args.account), args.spam)
        # Shown but not done (pending = "undone") is listed by `pending`, not served
        # again: `next` would otherwise return the same thread until it is done.
        items = [it for it in items if "new" in it.states.values()]
        if not items:
            print("nothing new pending" if inst.agent.pending == "undone" else "nothing pending")
            return 0
        # Whole threads up to the budget; the first one always, even if it is over.
        views, size = [], 0
        for it in items[:args.n]:
            v = agent.thread(inst, f"id:{it.ids[0]}", max_body)
            n = len(json.dumps(v, ensure_ascii=False, indent=2) if args.json else agent.render(v))
            if views and args.budget and size + n > args.budget:
                break
            views.append(v)
            size += n
        if args.budget and size > args.budget:
            log(f"(one thread is {size} characters, over --budget {args.budget}: "
                f"--max-body to cut bodies shorter)")
        return _emit_threads(inst, views, args, mark=True, left=len(items) - len(views))
    if act in ("read", "show"):
        views, keys = [], set()
        for ref in args.refs:
            v = agent.thread(inst, ref, max_body)
            if (v["account"], v["thread"]) not in keys:
                keys.add((v["account"], v["thread"]))
                views.append(v)
        return _emit_threads(inst, views, args, mark=act == "read")
    if act == "done":
        state = agent.ledger(inst)
        ids = []
        for ref in args.refs:
            if args.thread:
                v = agent.thread(inst, ref)
                unshown = agent.new_ids(v)
                if unshown:
                    log(f"{ref}: {len(unshown)} message(s) never shown — not done (agent read {ref})")
                ids += [m["id"] for m in v["messages"] if m["state"] == "seen"]
            else:
                ids.append(agent.bare(ref))
        never = [i for i in ids if i not in state]
        if never:
            raise MailkitError("never shown to an agent, not marked done (agent read first): "
                               + ", ".join(f"id:{i}" for i in never))
        ids = [i for i in ids if not state[i]["done"]]
        if not ids:
            print("nothing to mark done")
            return 0
        marked = agent.record(inst, "done", ids)
        for k, v in marked.items():
            print(f"done {k}: " + " ".join(f"id:{i}" for i in v))
        return 0
    if act == "unsee":
        if sum(map(bool, (args.refs, args.last, args.since))) != 1:
            raise MailkitError("agent unsee: ids, --last or --since TIME (one of them)")
        state = agent.ledger(inst)
        if args.refs:
            ids = [agent.bare(r) for r in args.refs]
        elif args.last:
            seen = [e for e in agent.entries(inst) if e["op"] == "seen" and e["id"] in state]
            batch = seen[-1].get("batch") if seen else None
            ids = [e["id"] for e in seen if batch and e.get("batch") == batch]
        else:
            try:
                t = datetime.fromisoformat(args.since).astimezone()
            except ValueError:
                raise MailkitError(f"--since: an ISO date or time, got {args.since!r}") from None
            ids = [k for k, v in state.items() if datetime.fromisoformat(v["seen"]) >= t]
        ids = [i for i in ids if i in state]
        if not ids:
            print("nothing to unsee")
            return 0
        marked = agent.record(inst, "unsee", ids)
        for k, v in marked.items():
            print(f"pending again {k}: {len(v)} message(s)")
        return 0
    if act == "attach":
        path, n = agent.attach(inst, args.ref, args.part, args.dest)
        print(f"wrote {n} bytes to {path}")
        return 0
    if act == "log":
        rows = agent.entries(inst, _agent_accounts(inst, args.account))[-args.n:]
        if args.json:
            print(json.dumps(rows, ensure_ascii=False, indent=2))
        else:
            for e in rows:
                print(f"{e['at']}  {e['account']:<16} {e['op']:<6} id:{e['id']}")
        return 0
    if act == "restore":
        for a in _agent_accounts(inst, args.account):
            if not seal.is_open(a):
                continue
            n, tagged, missing = agent.restore(a)
            print(f"{a.handle}: ledger {n} marked · index now tags {tagged} {agent.SEEN}"
                  + (f" · {missing} not in the index (gone from the mirror?)" if missing else ""))
        return 0
    return 0


def cmd_config(args) -> int:
    inst = _inst()
    print(f"config       {inst.config_path}")
    print(f"instance     {inst.name}")
    print(f"root         {inst.root}")
    print(f"send_policy  {inst.send_policy}")
    print(f"secrets      {inst.secret_backend}" + (f" ({inst.secret_command})" if inst.secret_command else ""))
    for a in inst.accounts.values():
        print(f"\n[{a.handle}] {a.from_header}")
        print(f"  imap {a.imap.host}:{a.imap.port} {a.imap.tls} · smtp {a.smtp.host}:{a.smtp.port} {a.smtp.tls}")
        if a.seal and seal.in_paddock():
            sealed = f"sealed: the host's; paddock seal open {a.paddock_seal}"
        else:
            sealed = f"sealed: {a.cipher_dir}" if a.seal else "plain"
        print(f"  store {a.mountpoint} ({sealed})")
        print(f"  notmuch profile {a.profile} · keyring {a.keyring or '-'}")
        print(f"  folders {a.folders} · sent_copy={a.sent_copy} · expunge={a.expunge}")
    ag = inst.agent
    print(f"\n[agent] since={ag.since or '(unset)'} · pending={ag.pending} · extract={ag.extract}"
          f" · ignore={list(ag.ignore)}")
    return 0


# ---------------------------------------------------------------- parser

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="mailkit", description=DESCRIPTION, epilog=EPILOG,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", metavar="<command>")

    def add(name, func, help_, desc=None):
        sp = sub.add_parser(name, help=help_, description=desc or help_,
                            formatter_class=argparse.RawDescriptionHelpFormatter)
        sp.set_defaults(func=func)
        return sp

    s = add("live", cmd_live, "aerc over IMAP, live — no mirror involved (the default with no command)")
    s.add_argument("account", nargs="?", help="account handle or 'all' (default: all)")

    s = add("archive", cmd_archive, "open + sync mirror(s), aerc on their notmuch index; closes on exit what it opened")
    s.add_argument("account", help="account handle or 'all'")

    s = add("open", cmd_open, "mount sealed store(s); passphrase from the keyring")
    s.add_argument("account", help="account handle or 'all'")

    s = add("close", cmd_close, "unmount sealed store(s), verified; exit 1 if one stays mounted")
    s.add_argument("account", nargs="?", help="account handle or 'all' (default: all)")

    s = add("status", cmd_status, "each account: open/closed/uninit/plain, size, drafts, keyring")
    s.add_argument("--json", action="store_true", help="machine-readable output")

    s = add("sync", cmd_sync, "mbsync + notmuch new + tag rules",
            "mbsync (read-only pull) + notmuch new + tag rules. A named account is opened\n"
            "first and left open; with no name, every account already open.")
    s.add_argument("account", nargs="?", help="account handle or 'all' (default: the open ones)")

    s = add("index", cmd_index, "notmuch new + tag rules, no network",
            "Index what is in the store and apply the tag rules, without syncing:\n"
            "after files were added or moved by hand. `sync` already does this.")
    s.add_argument("account", nargs="?", help="account handle or 'all' (default: the open ones)")

    s = add("init", cmd_init, "create the store(s): container + generated passphrase in the keyring")
    s.add_argument("account", help="account handle or 'all'")

    s = add("secret", cmd_secret, "read or store a credential in the account's keyring",
            "get: print the secret (what mbsync, gocryptfs and aerc call).\n"
            "set: store it in the account's own KeePassXC database (prompts for the value).\n"
            "kind: password (the IMAP/SMTP password, default) | cipher (the store passphrase).")
    s.add_argument("action", choices=["get", "set"])
    s.add_argument("account", help="account handle")
    s.add_argument("kind", nargs="?", default="password", choices=secrets.KINDS)

    s = add("keyrings", cmd_keyrings, "list the Secret Service collections (= open KeePassXC databases)",
            "List the Secret Service collections (= open KeePassXC databases).\n"
            "--check: print nothing; exit 0 if every named keyring (default: every\n"
            "keyring this instance's accounts use) is unlocked, 1 otherwise. For timers:\n"
            "  ExecCondition=mailkit keyrings --check")
    s.add_argument("--check", action="store_true", help="exit status only: 0 = all unlocked")
    s.add_argument("names", nargs="*", help="keyring names (with --check)")

    s = add("nm", cmd_nm, "run notmuch on one account's index",
            "Runs notmuch with the account's profile (its index, inside its store):\n"
            "  mailkit nm <account> search tag:unread\n"
            "  mailkit nm <account> show --format=json id:<msgid>")
    s.add_argument("account", help="account handle")
    s.add_argument("args", nargs=argparse.REMAINDER, help="notmuch arguments")

    s = add("draft", cmd_draft, "write, list, review drafts (the outbox)",
            "Drafts are MML files in the account's outbox, indexed by notmuch and tagged\n"
            "draft + review. Ids are Message-IDs (with or without id:), or a file path.\n"
            "MML: headers, blank line, body; attachments as\n"
            "  <#part type=application/pdf filename=/abs/path.pdf><#/part>")
    dsub = s.add_subparsers(dest="action", metavar="<action>", required=True)

    def dadd(name, help_):
        return dsub.add_parser(name, help=help_, description=help_)

    d = dadd("new", "new draft from a file or stdin (From and Message-ID filled in)")
    d.add_argument("account", help="account handle")
    d.add_argument("file", nargs="?", help="MML file, or - / nothing for stdin")
    d = dadd("reply", "draft a reply to the message matching a notmuch query")
    d.add_argument("account", help="account handle")
    d.add_argument("query", help="notmuch query, e.g. id:<msgid>")
    d.add_argument("--all", action="store_true", help="reply to all")
    d = dadd("forward", "draft a forward (quoted + original attached) of the first match")
    d.add_argument("account", help="account handle")
    d.add_argument("query", help="notmuch query")
    d = dadd("list", "drafts of the open accounts")
    d.add_argument("account", nargs="?", help="account handle or 'all' (default: all)")
    d.add_argument("--json", action="store_true", help="machine-readable output")
    for name, help_ in (("show", "print a draft"), ("path", "print a draft's file path"),
                        ("edit", "open a draft in $VISUAL/$EDITOR, reindex after (changed → back to review)")):
        d = dadd(name, help_)
        d.add_argument("ref", help="Message-ID or path")
    d = dadd("replace", "replace a draft's text from a file or stdin (same id, reindexed, back to review)")
    d.add_argument("ref", help="Message-ID or path")
    d.add_argument("file", nargs="?", help="MML file, or - / nothing for stdin")
    for name, help_ in (("approve", "mark draft(s) approved for `send --approved`"),
                        ("unapprove", "back to review"), ("discard", "delete draft(s)")):
        d = dadd(name, help_)
        d.add_argument("refs", nargs="*", help="Message-IDs or paths")
        if name == "approve":
            d.add_argument("--all", metavar="ACCOUNT", nargs="?", const="all",
                           help="approve every draft of ACCOUNT's outbox (default: all open accounts)")
            d.add_argument("--last", action="store_true",
                           help="approve the draft last printed by `draft show`, if unchanged since")

    s = add("send", cmd_send, "send draft(s): SMTP, copy to Sent, out of the outbox",
            "Sends the named drafts, or every approved one. All are checked first\n"
            "(placeholders, attachments, From); nothing leaves if one is unsendable.\n"
            "With send_policy = approved, a named draft must be approved too.")
    s.add_argument("refs", nargs="*", help="Message-IDs or paths")
    s.add_argument("--approved", metavar="ACCOUNT", nargs="?", const="all",
                   help="send every approved draft of ACCOUNT (default: all)")
    s.add_argument("--dry-run", action="store_true", help="print the compiled messages, send nothing")

    s = add("agent", cmd_agent, "for agents: process new mail without missing any (own seen/done state)",
            AGENT_HELP)
    asub = s.add_subparsers(dest="action", metavar="<action>", required=True)

    def aadd(name, help_, desc=None):
        return asub.add_parser(name, help=help_, description=desc or help_,
                               formatter_class=argparse.RawDescriptionHelpFormatter)

    def spam_opt(x):
        x.add_argument("--spam", choices=agent.SPAM_MODES, default="include",
                       help="spam is pending too (default); exclude it, or only it")

    def body_opts(x):
        x.add_argument("--max-body", type=int, default=12000, metavar="N",
                       help="cut each body after N characters, with a marker (default 12000)")
        x.add_argument("--full", action="store_true", help="never cut a body")
        x.add_argument("--json", action="store_true", help="machine-readable (schema 1)")

    x = aadd("pending", "list threads with pending mail, oldest first; marks nothing",
             "One line per thread with mail not yet processed by an agent, across the\n"
             "open accounts: date of the newest pending message, accounts (a Message-ID\n"
             "in several is listed once), pending/total, sender, subject, [spam], and\n"
             "[answered …] when we sent something later — in the thread, or replying to\n"
             "it from another account (both confirmed by the headers), or [answered? …]\n"
             "when we only wrote to that sender since: unconfirmed, read it.\n"
             "The id at the end is the ref for `agent read`.")
    x.add_argument("account", nargs="?", help="account handle or 'all' (default: all)")
    spam_opt(x)
    x.add_argument("--json", action="store_true", help="machine-readable (schema 1)")
    x = aadd("next", "print the next N pending threads, whole, and mark them seen",
             "The oldest N pending threads (default 1), each whole: every message,\n"
             "ours from Sent included, each labelled new / seen / done / ours / context.\n"
             "After printing, the `new` ones are marked seen. Context is not marked.\n"
             "Only threads with new mail: shown-but-not-done ones are in `pending`.\n"
             "Whole threads until --budget characters; the last line is ==== END …:\n"
             "if it is missing, the output was cut on the way — agent unsee --last.")
    x.add_argument("account", nargs="?", help="account handle or 'all' (default: all)")
    x.add_argument("-n", type=int, default=1, help="at most this many threads (default 1)")
    x.add_argument("--budget", type=int, default=20000, metavar="CHARS",
                   help="stop adding whole threads past CHARS of output (default 20000; 0: none)."
                   " Fewer threads than -n is normal: run next again")
    spam_opt(x)
    body_opts(x)
    x = aadd("read", "print the thread(s) of these messages and mark their new mail seen")
    x.add_argument("refs", nargs="+", help="Message-IDs (id:… as `agent pending` prints them)")
    body_opts(x)
    x = aadd("show", "print the thread(s) like `read`, marking nothing: mail as context")
    x.add_argument("refs", nargs="+", help="Message-IDs")
    body_opts(x)
    x = aadd("done", "mark seen messages done (what pending = \"undone\" waits for)",
             "Closes messages already shown to an agent; one never shown is refused —\n"
             "read it first. Only matters with [agent] pending = \"undone\".")
    x.add_argument("refs", nargs="+", help="Message-IDs")
    x.add_argument("--thread", action="store_true", help="every seen message of each ref's thread")
    x = aadd("unsee", "back to pending: these ids, the last read batch, or everything since a time")
    x.add_argument("refs", nargs="*", help="Message-IDs")
    x.add_argument("--last", action="store_true", help="what the last next/read marked")
    x.add_argument("--since", metavar="TIME", help="everything marked seen at or after TIME (ISO)")
    x = aadd("attach", "write one attachment to a file ([agent] extract = true)",
             "Parts and names are listed by read/show (\"Attachment: part N · name\").\n"
             "DEST: a file (never overwritten) or a directory (the attachment's name).")
    x.add_argument("ref", help="Message-ID")
    x.add_argument("part", help="part number, or the file name")
    x.add_argument("dest", help="file or directory")
    x = aadd("log", "the ledger: what was marked, when (newest last)")
    x.add_argument("account", nargs="?", help="account handle or 'all' (default: all)")
    x.add_argument("-n", type=int, default=50, help="last N entries (default 50)")
    x.add_argument("--json", action="store_true", help="machine-readable")
    x = aadd("restore", "re-tag agent-seen/agent-done from the ledger (after an index rebuild)")
    x.add_argument("account", nargs="?", help="account handle or 'all' (default: all)")

    add("config", cmd_config, "print the resolved config")
    return p


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    p = build_parser()
    # Completion and man-page helpers; answer before touching anything.
    if argv[:1] == ["__commands"]:
        print("\n".join(sorted(n for n in p._subparsers._group_actions[0].choices)))  # noqa: SLF001
        return 0
    if argv[:1] == ["__accounts"]:
        try:
            print("\n".join(load().accounts))
        except ConfigError:
            pass
        return 0
    if argv[:1] == ["__drafts"]:
        # `id:<msgid>\t<account> <flag> <subject>` for fish; --approved/--unapproved filter.
        want = argv[1] if len(argv) > 1 else None
        try:
            for a in load().accounts.values():
                if not seal.is_open(a):
                    continue
                for e in outbox.entries(a):
                    ok = "approved" in e.tags
                    if want == "--approved" and not ok or want == "--unapproved" and ok:
                        continue
                    subj = " ".join(e.headers.get("subject", "").split())[:50]
                    print(f"id:{e.msgid}\t{a.handle} {'approved' if ok else 'review'} {subj}")
        except (ConfigError, MailkitError, OSError):
            pass
        return 0
    if argv[:1] == ["__messages"]:
        # `id:<msgid>\t<date> <from> · <subject>` of an open account, for reply/forward.
        # A token with a notmuch prefix (from:, subject:, tag:, date:…) is a query over
        # the whole index; anything else is filtered by fish among the newest.
        # The query rides in the description: fish drops what does not contain the token.
        tok = argv[2].strip("'\"") if len(argv) > 2 else ""
        query = tok if ":" in tok and not tok.startswith("id:") else ""
        try:
            limit = int(os.environ.get("MAILKIT_COMPLETE_LIMIT") or 40)
            a = load().account(argv[1]) if len(argv) > 1 else None
            if a and seal.is_open(a):
                for mid, date, frm, subj in index.recent(a, query, limit):
                    print(f"id:{mid}\t{date} {frm[:24]} · {subj[:50]}" + (f"  [{tok}]" if query else ""))
        except (ConfigError, MailkitError, OSError, ValueError):
            pass
        return 0
    args = p.parse_args(argv)
    # SIGTERM/SIGHUP unwind like Ctrl-C, so `archive` still closes what it opened.
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
    try:
        if args.cmd is None:
            args.account = None
            return cmd_live(args)
        return args.func(args) or 0
    except (MailkitError, ConfigError) as e:
        print(f"mailkit: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
