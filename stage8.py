#!/usr/bin/env python3
"""stage8: ship properly from day one. Eight checkpoints for every change, one record per commit."""
from __future__ import annotations

import argparse
import ast
import concurrent.futures
import contextlib
import csv
import datetime as dt
import getpass
import hashlib
import html
import http.server
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import yaml

__version__ = "0.15.0"
RECORD_VERSION = 1

CONFIG = "stage8.yaml"
PLAN = ".stage8/plan.md"
SIGNERS = ".stage8/signers"
BRIEF = ".stage8/brief.md"
NOTES = "stage8"
CALENDAR = "stage8-calendar"  # hours and bookings: useful, but never evidence
STAGES = ["plan", "code", "build", "test", "release", "deploy", "operate", "monitor"]

# The core of the spec is this table: which named steps each tier demands.
# Tiers are cumulative, and the order here is the order the steps must run in.
REQUIRED = {
    "plan":    {1: ["intent"], 2: ["intent", "ticket"], 3: ["intent", "ticket", "compliance"]},
    "code":    {1: ["committed"], 2: ["committed", "branch"], 3: ["committed", "branch", "review"]},
    "build":   {1: [], 2: ["package"], 3: ["package", "sign"]},
    "test":    {1: ["lint"], 2: ["lint", "unit"], 3: ["lint", "unit", "e2e", "sast", "load"]},
    "release": {1: ["tag"], 2: ["tag", "version"], 3: ["tag", "version", "changelog"]},
    "deploy":  {1: ["push"], 2: ["push", "rollback"], 3: ["canary", "push", "rollback"]},
    "operate": {1: [], 2: ["config"], 3: ["config", "scaling", "flags", "secrets"]},
    "monitor": {1: ["ping"], 2: ["ping", "alerts"], 3: ["ping", "alerts", "traces", "feedback"]},
}
RESERVED = {"waive", "artifacts", "owner"}
DONE = {"passed", "waived", "noop"}
DEFAULT_TIMEOUT = 1800


class Stage8Error(Exception):
    """Usage or configuration problem: nothing was run."""


class StepError(Exception):
    """A step ran and did not pass."""


# ---------------------------------------------------------------- git

def git(*args, check=True, stdin=None, env=None):
    p = subprocess.run(["git", *args], input=stdin, text=True, capture_output=True,
                       env={**os.environ, **(env or {})})
    if check and p.returncode:
        raise Stage8Error(f"git {args[0]} failed: {p.stderr.strip() or p.stdout.strip()}")
    return p.stdout.strip() if check else p


def git_ok(*args):
    return git(*args, check=False).returncode == 0


# Notes and tags need a committer; CI machines often have none configured.
BOT = {f"GIT_{role}_{k}": v for role in ("AUTHOR", "COMMITTER")
       for k, v in (("NAME", "stage8"), ("EMAIL", "stage8@localhost"))}


START = "."  # where the user ran the command, so report paths land there


def enter_repo():
    global START
    START = os.getcwd()
    p = git("rev-parse", "--show-toplevel", check=False)
    if p.returncode:
        raise Stage8Error("not inside a git repository (run `git init` first)")
    os.chdir(p.stdout.strip())


def resolve(ref="HEAD"):
    p = git("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", check=False)
    if p.returncode:
        raise Stage8Error("no commits yet: commit something first" if ref == "HEAD"
                          else f"unknown commit: {ref}")
    return p.stdout.strip()


def dirty():
    return git("status", "--porcelain", "--untracked-files=all").splitlines()


def branch_name():
    return git("branch", "--show-current") or os.environ.get("GITHUB_REF_NAME", "")


def state_dir(repo="."):
    d = Path(repo, git("-C", str(repo), "rev-parse", "--git-common-dir")) / "stage8"
    d.mkdir(exist_ok=True)
    return d


# ---------------------------------------------------------------- config

class StrictLoader(yaml.SafeLoader):
    """SafeLoader that rejects duplicate keys instead of silently keeping the last."""


def _mapping(loader, node, deep=False):
    seen = set()
    for key_node, _ in node.value:
        key = loader.construct_object(key_node, deep=True)
        if key in seen:
            raise yaml.constructor.ConstructorError(
                None, None, f"duplicate key '{key}'", key_node.start_mark)
        seen.add(key)
    return yaml.SafeLoader.construct_mapping(loader, node, deep)


StrictLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping)


def load_config():
    path = Path(CONFIG)
    if not path.exists():
        raise Stage8Error(f"no {CONFIG} here (run `stage8 init`)")
    try:
        cfg = yaml.load(path.read_text(), StrictLoader)
    except yaml.YAMLError as e:
        raise Stage8Error(f"{CONFIG} is not valid YAML: {e}")
    if not isinstance(cfg, dict):
        raise Stage8Error(f"{CONFIG} must be a mapping")
    return cfg


def steps_of(cfg, stage):
    body = cfg["stages"].get(stage) or {}
    return {k: v for k, v in body.items() if k not in RESERVED}


def waivers_of(cfg, stage):
    return (cfg["stages"].get(stage) or {}).get("waive") or {}


def validate(cfg, tier=None):
    """Return (errors, gaps). Gaps are (stage, step) pairs the tier needs and nobody supplied."""
    errors, gaps = [], []
    unknown = set(cfg) - {"stage8", "project", "tier", "default_branch", "owner", "group", "people", "sync",
                          "roles", "site", "lead",
                          "stages"}
    errors += [f"unknown top-level key '{k}'" for k in sorted(map(str, unknown))]
    if cfg.get("stage8") != 1:
        errors.append("'stage8: 1' (the schema version) is required")
    if not isinstance(cfg.get("project"), str) or not cfg.get("project"):
        errors.append("'project' must be a name")
    errors += [f"'{k}' must be a name" for k in ("group", "sync")
               if k in cfg and not is_name(cfg[k])]
    if "owner" in cfg and not names_in(cfg["owner"]):
        errors.append("'owner' must be a name, or a list of names")
    if "lead" in cfg and not names_in(cfg["lead"]):
        errors.append("'lead' must be a name, or a list of names")
    if "site" in cfg and not re.fullmatch(r"https?://[^\s/]\S*", str(cfg["site"])):
        errors.append("'site' must be a web address starting with http:// or https://")
    roles = cfg.get("roles") or {}
    if not isinstance(roles, dict) or not all(is_name(k) and is_name(v) for k, v in roles.items()):
        errors.append("'roles' must map each name to a role")
    people, taken = cfg.get("people") or {}, {}
    if not isinstance(people, dict) or not all(
            is_name(n) and isinstance(v, list) and all(is_name(x) for x in v)
            for n, v in people.items()):
        errors.append("'people' must map each name to a list of emails and usernames")
    else:
        for name, others in people.items():
            for x in others:
                if taken.setdefault(x.lower(), name) != name:
                    errors.append(f"people: '{x}' is listed under both {taken[x.lower()]} and {name}")
    tier = tier or cfg.get("tier")
    if type(tier) is not int or tier not in (1, 2, 3):
        errors.append("'tier' must be 1, 2 or 3")
        return errors, gaps
    stages = cfg.get("stages")
    if not isinstance(stages, dict):
        errors.append("'stages' must list all eight stages")
        return errors, gaps
    for s in STAGES:
        if s not in stages:
            errors.append(f"stage '{s}' is missing: all eight must appear, even if empty")
    for s in stages:
        if s not in STAGES:
            errors.append(f"unknown stage '{s}': the eight stages are fixed")

    today = dt.date.today()
    for s in STAGES:
        body = stages.get(s) or {}
        if not isinstance(body, dict):
            errors.append(f"{s}: must be a mapping of step names to commands")
            continue
        if "owner" in body and not names_in(body["owner"]):
            errors.append(f"{s}: 'owner' must be a name, or a list of names")
        arts = body.get("artifacts")
        if arts is not None:
            if s != "build":
                errors.append(f"{s}: 'artifacts' belongs to the build stage")
            elif not isinstance(arts, list) or not all(isinstance(a, str) and a for a in arts):
                errors.append("build: 'artifacts' must be a list of paths or globs")
            elif any(Path(a).is_absolute() or ".." in Path(a).parts for a in arts):
                errors.append("build: 'artifacts' must stay inside the repository")
        steps = steps_of(cfg, s)
        for name, step in steps.items():
            errors += [f"{s}.{name}: {m}" for m in check_step(name, step)]
        known = [n for n in steps if n in REQUIRED[s][3]]
        if known != sorted(known, key=REQUIRED[s][3].index):
            order = ", ".join(n for n in REQUIRED[s][3] if n in known)
            errors.append(f"{s}: steps must be in this order: {order}")

        waive = body.get("waive") or {}
        if not isinstance(waive, dict):
            errors.append(f"{s}: 'waive' must map step names to reasons")
            continue
        for name, w in waive.items():
            where = f"{s}.waive.{name}"
            w = w if isinstance(w, dict) else {"reason": w}
            until = w.get("until")
            if name in steps:
                errors.append(f"{where}: step is both defined and waived")
            if name not in REQUIRED[s][3]:
                errors.append(f"{where}: not a step any tier requires, so there is nothing to waive")
            if not isinstance(w.get("reason"), str) or not w["reason"].strip():
                errors.append(f"{where}: needs a reason")
            if until is not None and type(until) is not dt.date:
                errors.append(f"{where}: 'until' must be a date like 2027-03-31")
            elif until and until < today:
                errors.append(f"{where}: waiver expired on {until}")
            elif tier == 3 and not until and name in REQUIRED[s][3]:
                errors.append(f"{where}: tier 3 waivers need an 'until' date")
        gaps += [(s, n) for n in REQUIRED[s][tier] if n not in steps and n not in waive]
    return errors, gaps


def is_name(v):
    return isinstance(v, str) and bool(v.strip()) and "\n" not in v


def names_in(v):
    """One name or several, always as a list. Empty means it wasn't valid."""
    v = v if isinstance(v, list) else [v]
    return v if v and all(map(is_name, v)) else []


def check_step(name, step):
    if not re.fullmatch(r"[a-z][a-z0-9_-]*", str(name)):
        return ["step names are lowercase letters, digits, - and _"]
    if isinstance(step, str) and step.strip():
        return []
    if not isinstance(step, dict):
        return ["must be a command, or a mapping with 'run' or 'use'"]
    out = []
    if ("run" in step) == ("use" in step):
        return ["needs exactly one of 'run' or 'use'"]
    if "use" in step:
        if step["use"] not in BUILTINS:
            return [f"unknown built-in '{step['use']}' (have: {', '.join(sorted(BUILTINS))})"]
        allowed = {"use"} | BUILTINS[step["use"]][1]
        if step["use"] == "ping" and not isinstance(step.get("url"), str):
            out.append("ping needs a 'url'")
    else:
        allowed = {"run", "timeout"}
        if not isinstance(step["run"], str) or not step["run"].strip():
            out.append("'run' must be a command")
    if "tool" in step and not is_name(step["tool"]):
        out.append("'tool' must be a name")
    if "link" in step and not (isinstance(step["link"], str) and LINK.fullmatch(step["link"])):
        out.append("'link' must be a web address, or one {output} that holds a web address")
    out += [f"unknown option '{k}'" for k in step if k not in allowed | {"tool", "link"}]
    for k in ("timeout", "retries"):
        if k in step and (type(step[k]) is not int or step[k] < 1):
            out.append(f"'{k}' must be a positive whole number")
    return out


def valid_config():
    cfg = load_config()
    errors, gaps = validate(cfg)
    if errors or gaps:
        lines = [f"{CONFIG} is not ready:"] + [f"  - {e}" for e in errors]
        lines += [f"  - tier {cfg.get('tier')} needs {s}.{n}: add a command or a waiver"
                  for s, n in gaps]
        raise Stage8Error("\n".join(lines))
    return cfg


# Names to recognise in a command. A step can always say `tool: Name` instead.
TOOLS = {
    "npm": "npm", "npx": "", "yarn": "Yarn", "pnpm": "pnpm", "bun": "Bun", "vite": "Vite",
    "react-scripts": "React Scripts", "next": "Next.js", "tsc": "TypeScript", "eslint": "ESLint",
    "prettier": "Prettier", "jest": "Jest", "vitest": "Vitest", "playwright": "Playwright",
    "cypress": "Cypress", "pytest": "pytest", "unittest": "Python unittest", "ruff": "Ruff",
    "mypy": "mypy", "go": "Go", "cargo": "Cargo", "mvn": "Maven", "gradle": "Gradle",
    "gradlew": "Gradle", "make": "Make", "docker": "Docker", "cosign": "Cosign",
    "semgrep": "Semgrep", "trivy": "Trivy", "snyk": "Snyk", "sonar-scanner": "SonarQube",
    "k6": "k6", "locust": "Locust", "vercel": "Vercel", "netlify": "Netlify", "fly": "Fly.io",
    "flyctl": "Fly.io", "kubectl": "Kubernetes", "helm": "Helm", "argocd": "Argo CD",
    "terraform": "Terraform", "aws": "AWS", "gcloud": "Google Cloud", "az": "Azure",
    "ansible-playbook": "Ansible", "gh": "GitHub", "glab": "GitLab", "curl": "curl",
}


LINK = re.compile(r"https?://[^\s{}/]*(\{\w+\})?[^\s]*|\{\w+\}")


def link_of(step):
    if not isinstance(step, dict):
        return ""
    if step.get("link"):
        return step["link"]
    url = step.get("url", "") if step.get("use") == "ping" else ""
    return "" if "${" in url else url


def fill_link(template, facts):
    """Put a release's own details into a link, or return "" if any are missing."""
    names = re.findall(r"\{(\w+)\}", template)
    if any(not facts.get(n) for n in names):
        return ""
    whole = re.fullmatch(r"\{(\w+)\}", template)
    url = str(facts[whole[1]]) if whole else re.sub(
        r"\{(\w+)\}", lambda m: urllib.parse.quote(str(facts[m[1]]), safe=""), template)
    return url if re.match(r"https?://[^\s/]", url) else ""


def tool_home(template):
    """Where a tool lives, when no particular release is meant."""
    if "{" not in template:
        return template
    m = re.match(r"https?://[^/{}\s]+(?=/)", template)
    return m[0] if m else ""


def commit_base():
    """The web address of this repository's commits, if `origin` is a host we know."""
    remote = git("remote", "get-url", "origin", check=False).stdout.strip()
    m = re.fullmatch(r"(?:https?://(?:[^@/]*@)?|ssh://git@|git@)"
                     r"(github\.com|gitlab\.com|bitbucket\.org)[:/]([\w./-]+?)(?:\.git)?/?", remote)
    if not m:
        return ""
    middle = {"github.com": "commit", "gitlab.com": "-/commit", "bitbucket.org": "commits"}[m[1]]
    return f"https://{m[1]}/{m[2]}/{middle}/"


def repository():
    """The repository's own name, and its page if it is on a host we know."""
    remote = git("remote", "get-url", "origin", check=False).stdout.strip()
    base = commit_base()
    if base:
        url = re.sub(r"/(-/)?commits?/$", "", base)
        return {"name": url.split("/", 3)[3], "url": url}
    # Somewhere else: show the last two parts, and never anything that could be a password.
    m = re.search(r"([\w.-]+/[\w.-]+?)(?:\.git)?/?$", re.sub(r"//[^/@]*@", "//", remote))
    return {"name": m[1] if m else "", "url": ""}


def tools_in(step, scripts):
    """Name the tools behind a step, looking inside `npm run` scripts one level down."""
    if isinstance(step, dict):
        if step.get("tool"):
            return [step["tool"]]
        if "use" in step:
            return ["stage8"]
        step = step.get("run", "")
    text = str(step)
    for name in re.findall(r"\b(?:npm|yarn|pnpm|bun) (?:run )?([\w:-]+)", text):
        text += "\n" + str(scripts.get(name, ""))
    found = []
    # Look only where a command can start, or at a script's own file name.
    for piece in re.split(r"&&|\|\||[;|\n(]", text):
        words = [w for w in piece.split() if not re.match(r"[A-Za-z_]\w*=", w)]
        while words and words[0] in ("npx", "bunx", "sudo", "exec", "time", "-y", "--yes"):
            words.pop(0)
        if not words:
            continue
        if words[0] in ("bash", "sh", "python", "python3", "node") and len(words) > 1:
            words = words[2:] if words[1] == "-m" and len(words) > 2 else words[1:]
        name = words[0].split("/")[-1]
        name = re.sub(r"\.(sh|py|js|mjs)$", "", name.split("@")[0] if name[:1] != "@" else name)
        if TOOLS.get(name) and TOOLS[name] not in found:
            found.append(TOOLS[name])
    return found


def tooling(cfg, package_json, commands=True):
    """What each stage uses and who looks after it, straight from the configuration."""
    try:
        scripts = json.loads(package_json or "{}").get("scripts") or {}
    except (ValueError, AttributeError):
        scripts = {}
    out = {}
    for s in STAGES:
        body = cfg["stages"].get(s) or {}
        steps = []
        for name, step in steps_of(cfg, s).items():
            shown = step if isinstance(step, str) else step.get("run") or f"built in: {step['use']}"
            steps.append({"name": name, "tools": tools_in(step, scripts),
                          "link": link_of(step), "home": tool_home(link_of(step)),
                          **({"command": shown.strip()} if commands else {})})
        owners = names_in(body.get("owner") or cfg.get("owner") or "")
        out[s] = {"owner": ", ".join(owners), "owners": owners, "steps": steps,
                  "waived": sorted(waivers_of(cfg, s))}
    return out


# ---------------------------------------------------------------- ledger

def digest(entry):
    body = {k: v for k, v in entry.items() if k not in ("hash", "sig")}
    return hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def read_ledger(sha):
    p = git("notes", f"--ref={NOTES}", "show", sha, check=False)
    if p.returncode:
        return []
    try:
        entries = [json.loads(line) for line in p.stdout.splitlines() if line.strip()]
        return sorted(entries, key=lambda e: e["seq"])
    except (ValueError, KeyError, TypeError):
        raise Stage8Error(f"the record on {sha[:12]} is corrupt (not valid ledger JSON)")


def check_chain(entries, sha):
    prev = ""
    for i, e in enumerate(entries):
        if e.get("v") != RECORD_VERSION:
            return f"entry {i}: unsupported record version {e.get('v')!r}"
        if e["seq"] != i:
            return f"entry {i}: sequence is broken (forked, missing or duplicated entry)"
        if e.get("sha") != sha:
            return f"entry {i}: belongs to a different commit"
        if e.get("prev") != prev:
            return f"entry {i}: does not follow the entry before it"
        if e.get("hash") != digest(e):
            return f"entry {i}: contents were changed after it was written"
        prev = e["hash"]
    return None


def append(sha, entries, **fields):
    e = {"v": RECORD_VERSION, "seq": len(entries), "prev": entries[-1]["hash"] if entries else "", "sha": sha,
         "at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
         "actor": actor(), "tool": f"stage8/{__version__}", "ran_on": ran_on(), **fields}
    e["hash"] = digest(e)
    if signing_key():
        e["sig"] = sign(e["hash"])
    entries.append(e)
    text = "\n".join(json.dumps(x, sort_keys=True) for x in entries)
    git("notes", f"--ref={NOTES}", "add", "-f", "-F", "-", sha, stdin=text, env=BOT)


def ran_on():
    """Which machine is doing this: a known automation service, or somebody's own computer."""
    e = os.environ
    known = [
        ("GITHUB_ACTIONS", "GitHub Actions", f"{e.get('GITHUB_SERVER_URL')}/{e.get('GITHUB_REPOSITORY')}"
                                             f"/actions/runs/{e.get('GITHUB_RUN_ID')}"),
        ("GITLAB_CI", "GitLab CI", e.get("CI_JOB_URL")),
        ("BITBUCKET_BUILD_NUMBER", "Bitbucket Pipelines",
         f"{e.get('BITBUCKET_GIT_HTTP_ORIGIN')}/pipelines/results/{e.get('BITBUCKET_BUILD_NUMBER')}"),
        ("CIRCLECI", "CircleCI", e.get("CIRCLE_BUILD_URL")),
        ("JENKINS_URL", "Jenkins", e.get("BUILD_URL")),
        ("CI", "Automation", ""),
    ]
    for flag, name, url in known:
        if e.get(flag):
            ok = re.match(r"https?://[^\s/]", url or "") and "None" not in url
            return {"name": name, **({"url": url} if ok else {})}
    return {"name": "Own computer"}


def signing_key():
    return os.environ.get("S8_SIGNING_KEY") or \
        git("config", "stage8.signingkey", check=False).stdout.strip()


def ssh_keygen(*args, stdin):
    try:
        return subprocess.run(["ssh-keygen", "-Y", *args], input=stdin, text=True,
                              capture_output=True)
    except FileNotFoundError:
        raise Stage8Error("signing needs ssh-keygen (part of OpenSSH)")


def sign(text):
    p = ssh_keygen("sign", "-n", "stage8", "-f", signing_key(), stdin=text)
    if p.returncode:
        raise Stage8Error(f"could not sign with {signing_key()}: {p.stderr.strip()}")
    return p.stdout


def signer_of(text, sig, signers):
    """The trusted name behind a signature, or None."""
    if not isinstance(sig, str) or not Path(signers).is_file():
        return None
    with tempfile.TemporaryDirectory() as d:
        f = Path(d) / "sig"
        f.write_text(sig)
        p = ssh_keygen("find-principals", "-s", str(f), "-f", str(signers), stdin="")
        if p.returncode or not p.stdout.strip():
            return None
        name = p.stdout.splitlines()[0]
        p = ssh_keygen("verify", "-n", "stage8", "-s", str(f), "-f", str(signers), "-I", name,
                       stdin=text)
    return None if p.returncode else name


def check_signatures(entries, signers):
    """Return (problem, names of everyone who signed)."""
    names = set()
    for i, e in enumerate(entries):
        who = signer_of(e["hash"], e.get("sig"), signers)
        if not who:
            why = "is not signed" if "sig" not in e else f"has no valid signature from {signers}"
            return f"entry {i}: {why}", names
        names.add(who)
    return None, names


def require_signing():
    """Tier 3 needs a working key that the project already trusts, before anything runs."""
    if not signing_key():
        raise Stage8Error("tier 3 records must be signed: run `stage8 sign-with KEY`, "
                          f"then commit {SIGNERS}")
    if not signer_of("preflight", sign("preflight"), SIGNERS):
        raise Stage8Error(f"your signing key is not in {SIGNERS}: add it with `stage8 trust`")


def actor():
    who = os.environ.get("GITHUB_ACTOR") or git("config", "user.email", check=False).stdout.strip()
    if who:
        return who
    try:
        return getpass.getuser()
    except (KeyError, OSError):
        return "unknown"


def replay(entries):
    """Current state per stage. Re-entering a stage invalidates everything after it."""
    state = {}
    for e in entries:
        i = STAGES.index(e["stage"])
        state = {s: v for s, v in state.items() if STAGES.index(s) < i}
        state[e["stage"]] = e
    return state


def first_open(state):
    for i, s in enumerate(STAGES):
        if s not in state or state[s]["status"] not in DONE:
            return i
    return len(STAGES)


def previous_shipped(sha):
    """Nearest ancestor that finished all eight stages."""
    p = git("notes", f"--ref={NOTES}", "list", check=False)
    noted = {line.split()[1] for line in p.stdout.splitlines()} if not p.returncode else set()
    if not noted - {sha}:
        return ""
    for c in git("rev-list", "--max-count=2000", sha).splitlines()[1:]:
        if c in noted and first_open(replay(read_ledger(c))) == len(STAGES):
            return c
    return ""


# ---------------------------------------------------------------- built-in steps

def read_plan(text):
    m = re.match(r"---\n(.*?)\n---\n", text, re.S)
    try:
        meta = yaml.safe_load(m.group(1)) if m else None
    except yaml.YAMLError:
        meta = None
    if not isinstance(meta, dict):
        raise StepError(f"{PLAN} has no readable header; recreate it with `stage8 plan`")
    return meta


def committed_plan(ctx):
    p = git("show", f"{ctx.sha}:{PLAN}", check=False)
    if p.returncode:
        raise StepError(f"no {PLAN} in this commit: run `stage8 plan \"what and why\"`, then commit")
    return p.stdout, read_plan(p.stdout)


def b_intent(ctx, opts, log):
    text, meta = committed_plan(ctx)
    if not str(meta.get("intent") or "").strip():
        raise StepError("the plan's intent is empty")
    anchor = meta.get("anchor")
    if anchor and not git_ok("merge-base", "--is-ancestor", str(anchor), ctx.sha):
        raise StepError(f"plan is anchored to {str(anchor)[:12]}, which is not in this history "
                        "(shallow clone, or a plan copied from another branch?)")
    if ctx.previous and git("show", f"{ctx.previous}:{PLAN}", check=False).stdout == text:
        msg = f"this plan already shipped with {ctx.previous[:12]}"
        if ctx.tier >= 2:
            raise StepError(msg + ": write a new one with `stage8 plan`")
        log("note: " + msg)
    log(f"intent: {meta['intent']}")
    return {}


def b_ticket(ctx, opts, log):
    ticket = str(committed_plan(ctx)[1].get("ticket") or "")
    if not ticket:
        raise StepError("the plan has no ticket: use `stage8 plan \"...\" --ticket ID`")
    if not re.fullmatch(opts.get("pattern", ".+"), ticket):
        raise StepError(f"ticket '{ticket}' does not match {opts['pattern']}")
    return {"ticket": ticket}


def b_committed(ctx, opts, log):
    if dirty():
        raise StepError("uncommitted changes")
    log(git("log", "-1", "--format=%h %an: %s", ctx.sha))
    return {}


def b_branch(ctx, opts, log):
    main = ctx.cfg.get("default_branch", "main")
    parents = git("log", "-1", "--format=%P", ctx.sha).split()
    subject = git("log", "-1", "--format=%s", ctx.sha)
    if ctx.branch and ctx.branch != main:
        log(f"on branch {ctx.branch}")
    elif len(parents) > 1 or re.search(r"\(#\d+\)$", subject):
        log("arrived by merge")
    else:
        raise StepError(f"committed straight to {main}: use a branch and merge it")
    return {}


def b_review(ctx, opts, log):
    author = git("log", "-1", "--format=%ae", ctx.sha).lower()
    # Not git's own trailer parser: a "BREAKING CHANGE:" line makes it ignore the whole block.
    body = git("log", "-1", "--format=%b", ctx.sha)
    emails = {m.lower() for m in re.findall(r"(?mi)^Reviewed-by:.*<([^>]+)>", body)}
    if not emails - {author}:
        raise StepError("no 'Reviewed-by: Name <email>' trailer from someone other than the author")
    log("reviewed by " + ", ".join(sorted(emails - {author})))
    return {"reviewed_by": ", ".join(sorted(emails - {author}))}


def b_syntax(ctx, opts, log):
    """Parse every tracked file whose format we can check without installing anything."""
    files = git("ls-files", "-z").split("\0")
    bad, n = [], 0
    for f in filter(None, files):
        p = Path(f)
        if not p.is_file() or p.is_symlink():
            continue
        try:
            if p.suffix == ".py":
                ast.parse(p.read_bytes(), f)
            elif p.suffix == ".json":
                if re.match(r"(ts|js)config|devcontainer", p.name) or ".vscode" in p.parts:
                    continue  # these allow comments
                json.loads(p.read_text())
            elif p.suffix in (".yml", ".yaml"):
                text = p.read_text()
                if "{{" in text:
                    continue  # probably a template
                list(yaml.compose_all(text, yaml.SafeLoader))
            elif p.suffix == ".sh" and shutil.which("bash"):
                subprocess.run(["bash", "-n", f], check=True, capture_output=True, text=True)
            elif p.suffix in (".mjs", ".cjs") and shutil.which("node"):
                subprocess.run(["node", "--check", f], check=True, capture_output=True, text=True)
            else:
                continue
        except subprocess.CalledProcessError as e:
            bad.append(f"{f}: {e.stderr.strip()}")
        except (SyntaxError, ValueError, yaml.YAMLError) as e:
            bad.append(f"{f}: {e}")
        n += 1
    log(f"checked {n} files")
    if bad:
        raise StepError("syntax errors:\n" + "\n".join(bad))
    return {}


def make_tag(tag, sha):
    p = git("rev-parse", "--verify", "--quiet", f"refs/tags/{tag}^{{commit}}", check=False)
    if p.returncode:
        git("tag", "-a", tag, "-m", tag, sha, env=BOT)
    elif p.stdout.strip() != sha:
        raise StepError(f"tag {tag} already points at another commit")


def b_tag(ctx, opts, log):
    tag = f"s8-{ctx.sha[:12]}"
    make_tag(tag, ctx.sha)
    log(tag)
    return {"tag": tag}


SEMVER = re.compile(r"v(\d+)\.(\d+)\.(\d+)$")


def last_version(sha):
    """Highest plain vX.Y.Z tag in this commit's history, as ((x, y, z), tag)."""
    tags = git("tag", "--merged", sha, "--list", "v*").splitlines()
    found = [(tuple(map(int, m.groups())), t) for t in tags if (m := SEMVER.match(t))]
    return max(found, default=((0, 0, 0), ""))


def commits_since(tag, sha):
    # Separators are \x01 and \x02 because str.strip() would eat \x1e and \x1f.
    raw = git("log", "--format=%h%x01%s%x01%b%x02", f"{tag}..{sha}" if tag else sha)
    return [r.strip("\n").split("\x01") for r in raw.split("\x02") if r.strip()]


def b_version(ctx, opts, log):
    here = [t for t in git("tag", "--points-at", ctx.sha).splitlines() if SEMVER.match(t)]
    if here:
        version = max(here, key=lambda t: tuple(map(int, SEMVER.match(t).groups())))
    else:
        (x, y, z), last = last_version(ctx.sha)
        commits = commits_since(last, ctx.sha)
        breaking = any(re.match(r"\w+(\([^)]*\))?!:", s) or "BREAKING CHANGE" in b
                       for _, s, b in commits)
        feature = any(re.match(r"feat(\([^)]*\))?!?:", s) for _, s, _ in commits)
        if not last:
            version = "v0.1.0"
        elif breaking and x:
            version = f"v{x + 1}.0.0"
        elif breaking or feature:
            version = f"v{x}.{y + 1}.0"
        else:
            version = f"v{x}.{y}.{z + 1}"
        make_tag(version, ctx.sha)
    log(version)
    return {"version": version}


def b_changelog(ctx, opts, log):
    parents = git("log", "-1", "--format=%P", ctx.sha).split()
    last = last_version(parents[0])[1] if parents else ""
    name = ctx.outputs.get("version", ctx.sha[:12])
    lines = [f"# {name}", ""] + [f"- {s} ({h})" for h, s, _ in commits_since(last, ctx.sha)]
    path = ctx.dir / f"{name}.changelog.md"
    path.write_text("\n".join(lines) + "\n")
    log(path.read_text())
    return {"changelog": str(path)}


def b_ping(ctx, opts, log):
    env = ctx.env()
    missing = [v for v in re.findall(r"\$\{(\w+)\}", opts["url"]) if not env.get(v)]
    if missing:
        raise StepError(f"the url uses {', '.join(missing)}, which is not set")
    url = re.sub(r"\$\{(\w+)\}", lambda m: env[m.group(1)], opts["url"])
    if not url.startswith(("http://", "https://")):
        raise StepError(f"not an http(s) url: {url}")
    tries = opts.get("retries", 5)
    for i in range(tries):
        try:
            with urllib.request.urlopen(url, timeout=opts.get("timeout", 10)) as r:
                log(f"{url} -> {r.status}")
                return {}
        except (urllib.error.URLError, OSError, ValueError) as e:
            log(f"try {i + 1}/{tries}: {e}")
        if i + 1 < tries:
            time.sleep(min(2 ** i, 15))
    raise StepError(f"{url} did not answer with a success status")


BUILTINS = {
    "intent": (b_intent, set()), "ticket": (b_ticket, {"pattern"}),
    "committed": (b_committed, set()), "branch": (b_branch, set()), "review": (b_review, set()),
    "syntax": (b_syntax, set()), "tag": (b_tag, set()), "version": (b_version, set()),
    "changelog": (b_changelog, set()), "ping": (b_ping, {"url", "retries", "timeout"}),
}


# ---------------------------------------------------------------- engine

class Context:
    def __init__(self, cfg, sha):
        self.cfg, self.sha, self.tier = cfg, sha, cfg["tier"]
        self.branch = branch_name()
        self.previous = previous_shipped(sha)
        self.dir = state_dir() / sha
        self.dir.mkdir(exist_ok=True)
        self.outputs = {}
        self.stage = self.step = ""

    def env(self):
        e = {**os.environ, "S8_SHA": self.sha, "S8_SHORT_SHA": self.sha[:12],
             "S8_PROJECT": self.cfg["project"], "S8_TIER": str(self.tier),
             "S8_BRANCH": self.branch, "S8_PREVIOUS_SHA": self.previous,
             "S8_STAGE": self.stage, "S8_STEP": self.step}
        e.update({f"S8_OUT_{k.upper()}": v for k, v in self.outputs.items()})
        return e


def run_command(command, ctx, log_path, timeout):
    out = ctx.dir / "output"
    out.write_text("")
    shell = ["bash", "-eo", "pipefail", "-c"] if shutil.which("bash") else ["sh", "-ec"]
    with open(log_path, "ab") as log:
        p = subprocess.Popen(shell + [command], stdout=log, stderr=subprocess.STDOUT,
                             stdin=subprocess.DEVNULL, start_new_session=True,
                             env={**ctx.env(), "S8_OUTPUT": str(out.resolve())})
        try:
            code = p.wait(timeout)
        except (subprocess.TimeoutExpired, KeyboardInterrupt) as e:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(p.pid, signal.SIGKILL)
            p.wait()
            raise StepError("interrupted" if isinstance(e, KeyboardInterrupt)
                            else f"timed out after {timeout}s")
    if code:
        raise StepError(f"exit code {code}")
    result = {}
    for line in out.read_text().splitlines():
        if not line.strip():
            continue
        key, eq, value = line.partition("=")
        if not eq or not re.fullmatch(r"[a-z][a-z0-9_]*", key):
            raise StepError(f"bad line in $S8_OUTPUT: {line!r} (expected key=value)")
        result[key] = value
    return result


def run_step(ctx, name, step, verbose):
    ctx.step = name
    log_path = ctx.dir / f"{STAGES.index(ctx.stage) + 1}-{ctx.stage}-{name}.log"
    log_path.write_text("")

    def log(msg):
        with open(log_path, "a") as f:
            f.write(msg + "\n")

    step = {"run": step} if isinstance(step, str) else step
    print(f"    {name:<12} ", end="", flush=True)
    start, error = time.monotonic(), None
    try:
        if "use" in step:
            outputs = BUILTINS[step["use"]][0](ctx, step, log)
        else:
            outputs = run_command(step["run"], ctx, log_path, step.get("timeout", DEFAULT_TIMEOUT))
        ctx.outputs.update(outputs)
    except KeyboardInterrupt:
        error, outputs = "interrupted", {}
    except (StepError, Stage8Error) as e:
        error, outputs = str(e), {}
    secs = time.monotonic() - start
    text = log_path.read_text(errors="replace")
    print(f"{'FAILED' if error else 'ok':<7} {secs:6.1f}s")
    if error or verbose:
        tail = text.rstrip().splitlines() if verbose else text.rstrip().splitlines()[-20:]
        for line in tail + ([error] if error else []):
            print("      | " + line.replace("\n", "\n      | "))
    if error:
        print(f"      log: {log_path}")
    rec = {"name": name, "status": "failed" if error else "passed", "ms": round(secs * 1000),
           "log_sha256": hashlib.sha256(log_path.read_bytes()).hexdigest()}
    if error:
        rec["error"] = error[:500]
    return rec, outputs


def hash_artifacts(patterns):
    """One digest per declared pattern, covering every file name and its bytes."""
    result, root = {}, Path(".")
    for pat in patterns:
        files = set()
        for hit in root.glob(pat):
            files |= {f for f in hit.rglob("*") if f.is_symlink() or f.is_file()} \
                if hit.is_dir() and not hit.is_symlink() else {hit}
        if not files:
            raise StepError(f"artifact '{pat}' matched no files")
        h = hashlib.sha256()
        for f in sorted(files, key=lambda f: f.as_posix()):
            if f.is_symlink():
                body = b"link:" + os.fsencode(os.readlink(f))
            else:
                body = f.read_bytes()
            h.update(f"{f.as_posix()}\0{hashlib.sha256(body).hexdigest()}\n".encode())
        result[pat] = "sha256:" + h.hexdigest()
    return result


def source_changed(ctx, with_untracked):
    if resolve() != ctx.sha:
        return "HEAD moved during the run"
    changed = [l for l in dirty() if with_untracked or not l.startswith("??")]
    if changed:
        shown = "\n".join("  " + l for l in changed[:10])
        return ("the working tree no longer matches the commit "
                f"(commit these, or add generated files to .gitignore):\n{shown}")
    return None


def run_stage(ctx, stage, built, verbose):
    """Run one stage and return the ledger fields describing what happened."""
    ctx.stage = stage
    print(f"{STAGES.index(stage) + 1}. {stage}")
    steps, outputs, artifacts, error = [], {}, {}, None
    todo = {n: s for n, s in steps_of(ctx.cfg, stage).items()
            if (stage, n) != ("deploy", "rollback")}
    for name, w in waivers_of(ctx.cfg, stage).items():
        w = w if isinstance(w, dict) else {"reason": w}
        until = f" (until {w['until']})" if w.get("until") else ""
        print(f"    {name:<12} waived  {w['reason']}{until}")
        rec = {"name": name, "status": "waived", "reason": w["reason"]}
        if w.get("until"):
            rec["until"] = str(w["until"])
        steps.append(rec)

    early = STAGES.index(stage) < STAGES.index("deploy")
    error = source_changed(ctx, early)
    if not error and stage == "deploy" and built:
        try:
            if hash_artifacts(built) != built:
                error = "artifacts differ from the ones that were built and tested"
        except StepError as e:
            error = f"{e} (rebuild with `stage8 run --from build`)"
    if not error:
        for name, step in todo.items():
            rec, out = run_step(ctx, name, step, verbose)
            steps.append(rec)
            outputs.update(out)
            if rec["status"] == "failed":
                error = f"{stage}.{name} failed"
                break
    if not error and stage == "build":
        try:
            artifacts = hash_artifacts((ctx.cfg["stages"]["build"] or {}).get("artifacts") or [])
        except StepError as e:
            error = str(e)
        if not error and ctx.tier >= 2 and "package" in todo and not artifacts \
                and "digest" not in outputs:
            error = ("nothing identifies what was built: list 'artifacts', "
                     "or write digest=... to $S8_OUTPUT")
    if not error and early:
        error = source_changed(ctx, True)
    ran = [s for s in steps if s["status"] == "passed"]
    if error:
        status = "failed"
        if not any(s["status"] == "failed" for s in steps):
            print("    FAILED  " + error)
    else:
        status = "passed" if ran else "waived" if steps else "noop"
        if status == "noop":
            print(f"    nothing required at tier {ctx.tier}")
    fields = {"stage": stage, "tier": ctx.tier, "status": status, "steps": steps}
    fields.update({k: v for k, v in (("outputs", outputs), ("artifacts", artifacts),
                                     ("error", error)) if v})
    return fields


@contextlib.contextmanager
def announced():
    """A small file that lets the dashboard show a run while it is happening."""
    path = state_dir() / "running"
    try:
        yield path
    finally:
        path.unlink(missing_ok=True)


@contextlib.contextmanager
def lock(repo=".", wait=5, name="lock"):
    """One writer at a time. Waits a little, because syncing holds this for a moment."""
    try:
        import fcntl
    except ImportError:  # no flock on this platform; run unlocked
        yield
        return
    with open(state_dir(repo) / name, "w") as f:
        until = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= until:
                    raise Stage8Error("another stage8 run is in progress in this repository")
                time.sleep(0.1)
        yield


def refs_of(name):
    return f"refs/notes/{name}", f"refs/notes/{name}-remote"


def remote_git(repo, *args):
    """Talk to a remote without ever stopping to ask for a password."""
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0",
           "GIT_SSH_COMMAND": os.environ.get("GIT_SSH_COMMAND", "ssh -oBatchMode=yes")}
    try:
        return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, env=env, timeout=60)
    except subprocess.TimeoutExpired:
        raise Stage8Error("the remote did not answer")


def why(p):
    lines = [l for l in p.stderr.strip().splitlines() if l.startswith(("fatal:", "error:", " !"))]
    return re.sub(r"//[^/@\s]*@", "//", lines[0] if lines else p.stderr.strip()[:200])


def has_ref(repo, ref):
    return git_ok("-C", str(repo), "rev-parse", "--verify", "--quiet", ref)


def pull_records(remote, repo=".", wait=5):
    """Bring in everyone else's commits and records. Changes no files and sends nothing."""
    p = remote_git(repo, "fetch", "--quiet", remote)
    if p.returncode:
        raise Stage8Error(why(p))
    p = remote_git(repo, "ls-remote", remote, *(refs_of(n)[0] for n in (NOTES, CALENDAR)))
    if p.returncode:
        raise Stage8Error(why(p))
    there = {line.split("\t")[-1] for line in p.stdout.splitlines()}
    for name in (NOTES, CALENDAR):
        ours, theirs = refs_of(name)
        if ours not in there:
            continue
        p = remote_git(repo, "fetch", "--quiet", remote, f"+{ours}:{theirs}")
        if p.returncode:
            raise Stage8Error(why(p))
        # A run holds the record's lock until it ends; hours needn't wait for that.
        with lock(repo, wait, "lock" if name == NOTES else "calendar-lock"):
            if has_ref(repo, ours):
                git("-C", str(repo), "notes", f"--ref={name}", "merge", "-q", "-s",
                    "cat_sort_uniq", theirs, env=BOT)
            else:
                git("-C", str(repo), "update-ref", ours, theirs)


def push_records(remote, repo=".", names=(NOTES, CALENDAR)):
    """Send what we hold. If someone else got there first, take theirs in and try again."""
    sent_any = False
    for name in names:
        ours, theirs = refs_of(name)
        if not has_ref(repo, ours):
            continue
        for attempt in range(4):
            sent = git("-C", str(repo), "rev-parse", ours)
            p = remote_git(repo, "push", "--quiet", remote, f"{sent}:{ours}")
            if not p.returncode:
                git("-C", str(repo), "update-ref", theirs, sent)
                sent_any = True
                break
            if attempt == 3 or not re.search(r"fetch first|non-fast-forward|cannot lock ref", p.stderr):
                raise Stage8Error(why(p))
            pull_records(remote, repo)
    return sent_any


def unsent(repo):
    """Do we hold anything the remote had not got when we last looked?"""
    return any(has_ref(repo, ours) and not (
        has_ref(repo, theirs) and
        git_ok("-C", str(repo), "merge-base", "--is-ancestor", ours, theirs))
        for ours, theirs in map(refs_of, (NOTES, CALENDAR)))


# --- the calendar: who is free, and what is booked ---------------------------------------------

HALF_HOUR = 1800


def to_slot(text):
    """'2027-01-04T09:30Z' as a count of half hours, so every time zone agrees on it."""
    if not isinstance(text, str) or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:(00|30)Z", text):
        raise ValueError("not a half hour")
    return int(dt.datetime.fromisoformat(text[:-1] + "+00:00").timestamp()) // HALF_HOUR


def from_slot(n):
    return dt.datetime.fromtimestamp(n * HALF_HOUR, dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")


def read_event(line):
    """One line of the calendar, or None if it isn't one we understand."""
    try:
        e = json.loads(line)
        if e["v"] != 1 or not all(map(is_name, (e["id"], e["at"], e["by"]))):
            return None
        if e["type"] == "cancel":
            return e if is_name(e["booking"]) else None
        e["slots"] = [[to_slot(a), to_slot(b)] for a, b in e["times"]]
        if not e["slots"] or any(not a < b <= a + 48 for a, b in e["slots"]):
            return None
        if e["type"] == "hours":
            return e if isinstance(e["free"], bool) else None
        ok = (e["type"] == "booking" and e["kind"] in ("meeting", "work") and is_name(e["title"])
              and names_in(e["with"]) and isinstance(e["run"], str) and e["stage"] in ["", *STAGES])
        return e if ok else None
    except (ValueError, KeyError, TypeError, OverflowError):
        return None


def calendar_page():
    """Notes hang on an object. This one is the same everywhere, so everyone's notes meet."""
    return git("hash-object", "-w", "--stdin", stdin="stage8 calendar\n")


def read_calendar():
    """Apply everyone's entries in order: free hours by person, and the bookings still standing."""
    p = git("notes", f"--ref={CALENDAR}", "show", calendar_page(), check=False)
    events = [e for e in map(read_event, p.stdout.splitlines()) if e] if not p.returncode else []
    since = int(time.time()) // HALF_HOUR - 7 * 48
    hours, booked = {}, {}
    for e in sorted(events, key=lambda e: (e["at"], e["id"])):
        if e["type"] == "hours":
            mine = hours.setdefault(e["by"], set())
            for a, b in e["slots"]:
                (mine.update if e["free"] else mine.difference_update)(range(max(a, since), b))
        elif e["type"] == "booking":
            booked[e["id"]] = {k: e[k] for k in ("id", "by", "kind", "title", "slots", "with", "run", "stage")}
    for e in events:  # last, so a cancellation holds whatever two computers' clocks say
        if e["type"] == "cancel":
            booked.pop(e["booking"], None)
    out = {}
    for who, slots in hours.items():
        spans = []
        for n in sorted(slots):
            if spans and spans[-1][1] == n:
                spans[-1][1] = n + 1
            else:
                spans.append([n, n + 1])
        out[who] = spans
    return {"hours": out, "bookings": sorted((b for b in booked.values() if b["slots"][-1][1] > since),
                                             key=lambda b: b["slots"][0])}


def leads_of(cfg):
    """Who may book other people's time: the lead, or else whoever looks after the plan."""
    plan = (cfg.get("stages") or {}).get("plan") or {}
    return names_in(cfg.get("lead") or plan.get("owner") or cfg.get("owner") or "")


def person_of(ids, people):
    """The name these emails and usernames go by in one project, and everything they answer to."""
    ids = [i for i in ids if i]
    low = {i.lower() for i in ids}
    name = next((n for n, also in people.items() if low & {x.lower() for x in [n, *also]}),
                ids[-1] if ids else "")
    return name, low | {name.lower()}


def git_ids():
    """Who git says is working here. One repository can use a different name from the next."""
    return [git("config", k, check=False).stdout.strip() for k in ("user.email", "user.name")]


def write_calendar(cfg, ids, ask):
    """Check one request from the dashboard, and add it. People change only their own hours."""
    you, names = person_of(ids, cfg.get("people") or {})
    if not you:
        raise Stage8Error("git doesn't know your name yet: set user.name and user.email")
    lead = bool(names & {n.lower() for n in leads_of(cfg)})
    event = {"v": 1, "id": os.urandom(8).hex(), "by": you, "type": ask.get("type"),
             "at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="microseconds")}
    if event["type"] == "cancel":
        old = next((b for b in read_calendar()["bookings"] if b["id"] == ask.get("booking")), None)
        if not old:
            raise Stage8Error("that booking has already gone")
        if not lead and old["by"].lower() not in names:
            raise Stage8Error("only the lead, or whoever booked it, can cancel this")
        event["booking"] = old["id"]
    else:
        spans, now = ask.get("slots"), int(time.time()) // HALF_HOUR
        if not isinstance(spans, list) or not 0 < len(spans) <= 400 or not all(
                isinstance(x, list) and len(x) == 2 and all(type(n) is int for n in x)
                and now - 7 * 48 <= x[0] < x[1] <= min(x[0] + 48, now + 90 * 48) for x in spans):
            raise Stage8Error("pick a time in the next three months")
        event["times"] = [[from_slot(a), from_slot(b)] for a, b in spans]
        if event["type"] == "hours":
            event["free"] = ask.get("free")
        else:
            if not lead:
                raise Stage8Error("only the project's lead can book people's time")
            if spans[-1][1] <= now:
                raise Stage8Error("that time has already passed")
            event |= {k: ask.get(k) for k in ("kind", "title", "with", "run", "stage")}
            if not is_name(event["title"]) or len(event["title"]) > 120:
                raise Stage8Error("give it a name, up to 120 characters")
            if not isinstance(event["with"], list) or not names_in(event["with"]) or len(event["with"]) > 50:
                raise Stage8Error("choose who it is for")
            if event["run"] and not (re.fullmatch(r"[0-9a-f]{40}", str(event["run"])) and git_ok(
                    "cat-file", "-e", f"{event['run']}^{{commit}}")):
                raise Stage8Error("that run isn't in this project")
    line = json.dumps(event, sort_keys=True, ensure_ascii=False)
    if not read_event(line):
        raise Stage8Error("that isn't something the calendar can hold")
    with lock(wait=5, name="calendar-lock"):
        at = calendar_page()
        p = git("notes", f"--ref={CALENDAR}", "show", at, check=False)
        old = p.stdout.rstrip("\n").splitlines() if not p.returncode else []
        git("notes", f"--ref={CALENDAR}", "add", "-f", "-F", "-", at,
            stdin="\n".join([*old, line]) + "\n", env=BOT)


def cmd_run(a):
    """Run, and share the result with the team if the project asks for that."""
    remote = None if a.unsigned else valid_config().get("sync")
    if remote:
        try:
            pull_records(remote)
        except Stage8Error as e:
            print(f"warning: could not get the team's records ({e}). Continuing with yours.",
                  file=sys.stderr)
    result = run_stages(a)
    if remote:
        try:
            if push_records(remote):
                print(f"Records shared through {remote}.")
        except Stage8Error as e:
            print(f"warning: these records are only on this computer ({e}). "
                  "Run `stage8 sync` when you can.", file=sys.stderr)
    return result


def run_stages(a):
    cfg, sha = valid_config(), resolve()
    if dirty():
        raise Stage8Error("commit your changes first, and add generated files to .gitignore: "
                          "a run describes exactly one commit\n" +
                          "\n".join("  " + l for l in dirty()[:10]))
    if a.unsigned and STAGES.index(a.to) >= STAGES.index("release"):
        raise Stage8Error("--unsigned is only for checks: use it with --to test or earlier")
    if cfg["tier"] == 3 and not a.unsigned:
        require_signing()
    with lock(), announced() as running:
        entries = read_ledger(sha)
        if problem := check_chain(entries, sha):
            raise Stage8Error(f"refusing to extend a broken record: {problem}")
        if cfg["tier"] == 3 and not a.unsigned and (problem := check_signatures(entries, SIGNERS)[0]):
            raise Stage8Error(f"refusing to build on an untrusted record: {problem}")
        state = replay(entries)
        start, end = first_open(state), STAGES.index(a.to)
        if a.from_:
            want = STAGES.index(a.from_)
            if want > start:
                raise Stage8Error(f"cannot start at {a.from_}: {STAGES[start]} has not passed yet")
            start = want
        print(f"{cfg['project']}  {sha[:12]}  tier {cfg['tier']}")
        if start > end:
            print(f"already done through {a.to} (use --from to repeat a stage)")
            return 0
        ctx = Context(cfg, sha)
        for s in STAGES[:start]:
            print(f"{STAGES.index(s) + 1}. {s}: already {state[s]['status']}")
            ctx.outputs.update(state[s].get("outputs", {}))
        built = state.get("build", {}).get("artifacts", {})
        for s in STAGES[start:end + 1]:
            running.write_text(json.dumps({"pid": os.getpid(), "sha": sha, "stage": s}))
            fields = run_stage(ctx, s, built, a.verbose)
            if not a.unsigned:
                append(sha, entries, **fields)
            if s == "build":
                built = fields.get("artifacts", {})
            if fields["status"] == "failed":
                roll_back(ctx, entries, s, fields, a.verbose)
                print(f"\nStopped at {s}. Fix it and run again; finished stages are kept "
                      "unless you make a new commit.")
                return 1
    print(f"\n{sha[:12]} passed through {a.to}." +
          (" Nothing was recorded." if a.unsigned else ""))
    return 0


def roll_back(ctx, entries, stage, fields, verbose):
    i = STAGES.index(stage)
    touched = any(x["status"] in ("passed", "failed") for x in fields["steps"])
    if i < STAGES.index("deploy") or (stage == "deploy" and not touched):
        return  # nothing went live
    if not any(n != "rollback" for n in steps_of(ctx.cfg, "deploy")):
        return  # deploy was waived
    step = steps_of(ctx.cfg, "deploy").get("rollback")
    if not step:
        print("No deploy.rollback step is defined, so the deployment was left as it is.")
        return
    print("Rolling back")
    ctx.stage = "deploy"
    rec, _ = run_step(ctx, "rollback", step, verbose)
    ok = rec["status"] == "passed"
    append(ctx.sha, entries, stage="deploy", tier=ctx.tier, steps=[rec],
           status="rolled_back" if ok else "rollback_failed", error=f"{stage} failed")
    if not ok:
        print("ROLLBACK FAILED: the live environment needs a person now.")


# ---------------------------------------------------------------- other commands

def cmd_plan(a):
    anchor = resolve() if git_ok("rev-parse", "--verify", "--quiet", "HEAD") else None
    meta = {"intent": a.intent, "ticket": a.ticket, "anchor": anchor,
            "created": dt.date.today().isoformat()}
    # Close the loop: carry the last live failure into the next plan.
    if anchor:
        for c in git("rev-list", "--max-count=50", anchor).splitlines():
            if entries := read_ledger(c):
                live = [e for e in entries if e["stage"] in ("deploy", "operate", "monitor")
                        and e["status"] == "failed"]
                if live and first_open(replay(entries)) < len(STAGES):
                    meta["follows"] = f"{c[:12]}: {live[-1]['error']}"
                break
    Path(PLAN).parent.mkdir(exist_ok=True)
    head = yaml.safe_dump({k: v for k, v in meta.items() if v}, sort_keys=False, allow_unicode=True)
    Path(PLAN).write_text(f"---\n{head}---\n\n# {a.intent}\n\n## Done when\n\n- [ ] \n")
    print(f"wrote {PLAN}: commit it with your change")
    if "follows" in meta:
        print(f"linked to the last failure: {meta['follows']}")
    return 0


def cmd_status(a):
    sha = resolve(a.commit)
    entries = read_ledger(sha)
    state, problem = replay(entries), check_chain(entries, sha)
    if a.json:
        print(json.dumps({"sha": sha, "intact": problem is None, "problem": problem,
                          "complete": first_open(state) == len(STAGES),
                          "stages": {s: state.get(s) for s in STAGES}}, indent=2))
        return 0
    print(f"{sha[:12]}  {git('log', '-1', '--format=%s', sha)}")
    for i, s in enumerate(STAGES, 1):
        e = state.get(s)
        if not e:
            print(f"{i}. {s:<9} not run")
            continue
        parts = [x["name"] + ("" if x["status"] == "passed" else f" ({x['status']})")
                 for x in e["steps"]]
        print(f"{i}. {s:<9} {e['status']:<12} {', '.join(parts)}")
    if problem:
        print(f"RECORD NOT INTACT: {problem}")
    return 0


def cmd_verify(a):
    sha = resolve(a.commit)
    entries = read_ledger(sha)
    if problem := check_chain(entries, sha):
        print(f"FAIL {sha[:12]}: {problem}")
        return 1
    done = first_open(replay(entries))
    if done <= STAGES.index(a.through):
        print(f"FAIL {sha[:12]}: {STAGES[done]} has not passed")
        return 1
    problem, names = check_signatures(entries, a.signers)
    if problem and (a.signed or any(e["tier"] == 3 for e in entries)):
        print(f"FAIL {sha[:12]}: {problem}")
        return 1
    signed = "not fully signed" if problem else "signed by " + ", ".join(sorted(names))
    waived = [f"{e['stage']}.{x['name']}" for e in replay(entries).values()
              for x in e["steps"] if x["status"] == "waived"]
    print(f"OK {sha[:12]}: passed through {a.through}, record intact, {signed}"
          + (f"; waived: {', '.join(waived)}" if waived else ""))
    return 0


def cmd_trust(a):
    try:
        key = " ".join(Path(a.pubkey).expanduser().read_text().split()[:2])
    except OSError as e:
        raise Stage8Error(f"cannot read {a.pubkey}: {e.strerror}")
    if not re.fullmatch(r"(ssh|ecdsa|sk-ssh|sk-ecdsa)-\S+ \S+", key):
        raise Stage8Error(f"{a.pubkey} is not an SSH public key")
    if not re.fullmatch(r"[\w.@+-]+", a.name):
        raise Stage8Error("signer names may use letters, digits and . _ @ + -")
    path = Path(SIGNERS)
    path.parent.mkdir(exist_ok=True)
    have = path.read_text() if path.exists() else ""
    line = f'{a.name} namespaces="stage8" {key}'
    if line not in have.splitlines():
        path.write_text(have + line + "\n")
    print(f"{a.name} is trusted once you commit {SIGNERS}")
    return 0


def cmd_sign_with(a):
    key = str(Path(a.key).expanduser().absolute()).removesuffix(".pub")
    a.name, a.pubkey = a.name or actor(), key + ".pub"
    cmd_trust(a)
    git("config", "stage8.signingkey", key)
    print("records made on this machine will be signed")
    return 0


WORKFLOW = """\
name: stage8
on:
  pull_request:
  push: {branches: [%s]}
permissions: {contents: write}
concurrency: stage8-${{ github.ref }}
jobs:
  stage8:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
        with: {fetch-depth: 0}   # plans, versions and records need the history
      - uses: actions/setup-python@v7
        with: {python-version: "3.13"}
      - run: python -m pip install pyyaml
      - name: Load the signing key, if there is one
        if: github.event_name == 'push'
        env: {KEY: "${{ secrets.STAGE8_SIGNING_KEY }}"}
        run: |
          if [ -n "$KEY" ]; then
            (umask 077; printf '%%s\\n' "$KEY" > "$RUNNER_TEMP/stage8-key")
            echo "S8_SIGNING_KEY=$RUNNER_TEMP/stage8-key" >> "$GITHUB_ENV"
          fi
      # Pull requests get no key, so they run the checks without a tier 3 record.
      - if: github.event_name == 'pull_request'
        run: python tools/stage8.py run --to test --unsigned
      - if: github.event_name == 'push'
        run: python tools/stage8.py sync && python tools/stage8.py run
      - if: always() && github.event_name == 'push'
        run: python tools/stage8.py sync && git push origin --tags
"""


def cmd_ci(a):
    main = str(load_config().get("default_branch", "main"))
    tool, flow = Path("tools/stage8.py"), Path(".github/workflows/stage8.yml")
    if flow.exists() and not a.force:
        raise Stage8Error(f"{flow} already exists (use --force to replace it)")
    source = Path(__file__).resolve().read_text()
    for path, text in ((tool, source), (flow, WORKFLOW % json.dumps(main))):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        print(f"wrote {path}")
    print("commit both; for signed records add a repository secret named STAGE8_SIGNING_KEY")
    return 0


VERCEL = r"""#!/usr/bin/env bash
# Deploy, check and roll back a finished build folder on Vercel.
# Written by `stage8 recipe vercel`. It is yours to edit.
set -euo pipefail
PROJECT=@PROJECT@
SITE=@SITE@
FOLDER=@FOLDER@
vercel() { npx -y vercel@69.7.0 "$@" 2>&1; }

# Find the unique address of one deployment in Vercel's output.
address() { grep -oE "$PROJECT-[a-z0-9]{9}-[a-z0-9-]+\.vercel\.app" <<< "$1" | head -n 1; }

live() {
  local out
  out=$(vercel inspect "$SITE" --json) || { echo "$out" >&2; return 1; }
  address "$out"
}

case "$1" in
  before)  # Rollback has to be told which deployment to return to, so note it first.
    old=$(live)
    echo "live now: $old"
    echo "before=$old" >> "$S8_OUTPUT"
    ;;
  push)  # Promote explicitly: after a rollback Vercel stops putting new deployments live.
    out=$(vercel deploy "$FOLDER" --prod --skip-domain --yes --project "$PROJECT") || { echo "$out"; exit 1; }
    echo "$out"
    new=$(address "$out")
    vercel promote "$new" --yes
    echo "deployed=$new" >> "$S8_OUTPUT"
    ;;
  check)  # A page that loads could still be the old version, so compare the commit.
    for _ in $(seq 10); do
      seen=$(curl -fsS "https://$SITE/version.txt?now=$(date +%s)" || true)
      echo "live: ${seen:-nothing}  expected: $S8_SHA"
      [ "$seen" = "$S8_SHA" ] && exit 0
      sleep 3
    done
    exit 1
    ;;
  rollback)
    [ "$(live)" = "$S8_OUT_BEFORE" ] || vercel rollback "$S8_OUT_BEFORE" --yes
    for _ in $(seq 10); do
      now=$(live)
      echo "live: $now  expected: $S8_OUT_BEFORE"
      [ "$now" = "$S8_OUT_BEFORE" ] && exit 0
      sleep 3
    done
    exit 1
    ;;
esac
"""


def cmd_recipe(a):
    for value, what in ((a.project, "project"), (a.site, "site"), (a.folder, "folder")):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", value):
            raise Stage8Error(f"'{value}' does not look like a {what}")
    path = Path("ci/vercel.sh")
    if path.exists() and not a.force:
        raise Stage8Error(f"{path} already exists (use --force to replace it)")
    path.parent.mkdir(exist_ok=True)
    path.write_text(VERCEL.replace("@PROJECT@", a.project).replace("@SITE@", a.site)
                    .replace("@FOLDER@", a.folder))
    print(f"""wrote {path}

1. In {CONFIG}, add this to the end of your build.package command:
     && echo "$S8_SHA" > {a.folder}/version.txt

2. Replace the deploy and monitor stages with:

  deploy:
    before: bash ci/vercel.sh before
    push: {{run: bash ci/vercel.sh push, link: "https://{{deployed}}"}}
    rollback: bash ci/vercel.sh rollback
  monitor:
    ping: {{use: ping, url: "https://{a.site}"}}
    version: bash ci/vercel.sh check

The site needs one deployment before stage8 can take over:
     npx vercel deploy {a.folder} --prod --yes --project {a.project}

After that, `stage8 run` deploys to https://{a.site}.""")
    return 0


# ---------------------------------------------------------------- evidence report

def ages(shas):
    """Position in history, oldest first. Settles ties between things in the same second."""
    shas = [c for c in shas if git_ok("cat-file", "-e", f"{c}^{{commit}}")]
    listed = git("rev-list", "--topo-order", "--reverse", *shas).splitlines() if shas else []
    return {c: i for i, c in enumerate(listed)}


def collect(since, until, signers):
    """Every deployment in the window, and every mainline commit that never went through one."""
    p = git("notes", f"--ref={NOTES}", "list", check=False)
    noted = [line.split()[1] for line in p.stdout.splitlines()] if not p.returncode else []
    rows, covered = [], set()
    for sha in noted:
        if not git_ok("cat-file", "-e", f"{sha}^{{commit}}"):
            continue
        entries = read_ledger(sha)
        broken = check_chain(entries, sha)
        unsigned, names = check_signatures(entries, signers) if not broken else (None, set())
        for i, e in enumerate(entries):
            shipped = any(s["status"] != "waived" for s in e["steps"])
            if e["stage"] != "deploy" or e["status"] not in ("passed", "failed") or not shipped:
                continue
            covered.add(sha)
            if not since <= e["at"][:10] <= until:
                continue
            after = []
            for x in entries[i + 1:]:
                if STAGES.index(x["stage"]) < STAGES.index("deploy") or \
                        (x["stage"] == "deploy" and x["status"] in ("passed", "failed")):
                    break
                after.append(x)
            # What was true when it shipped, plus what operate and monitor said afterwards.
            state = {**replay(entries[:i + 1]), **{x["stage"]: x for x in after
                                                   if x["stage"] != "deploy"}}
            back = [x["status"] for x in after if x["stage"] == "deploy"]
            if back:
                outcome = "Rolled back" if back[-1] == "rolled_back" else "Rollback failed"
            elif e["status"] == "failed":
                outcome = "Deploy failed"
            elif any(x["status"] == "failed" for x in after):
                outcome = "Live, checks failed"
            elif state.get("monitor", {}).get("status") in DONE:
                outcome = "Live"
            else:
                outcome = "Live, not monitored"
            outs = {k: v for x in state.values() for k, v in x.get("outputs", {}).items()}
            steps = [(st, x) for st in STAGES if st in state for x in state[st]["steps"]]
            plan = git("show", f"{sha}:{PLAN}", check=False).stdout
            try:
                meta = read_plan(plan)
            except StepError:
                meta = {}
            review = outs.get("reviewed_by") or (
                "Review step passed" if any(st == "code" and x["name"] == "review" and
                                            x["status"] == "passed" for st, x in steps) else "")
            rows.append({
                "plan": plan, "deployed_at": e["at"], "commit": sha, "version": outs.get("version", ""),
                "change": git("log", "-1", "--format=%s", sha),
                "author": git("log", "-1", "--format=%ae", sha),
                "intent": str(meta.get("intent") or ""), "ticket": str(meta.get("ticket") or ""),
                "reviewed_by": review, "deployed_by": e["actor"], "tier": e["tier"],
                "outcome": outcome,
                "tests": ", ".join(x["name"] for st, x in steps
                                   if st == "test" and x["status"] == "passed"),
                "waived": "; ".join(f"{st}.{x['name']}: {x['reason']}" +
                                    (f" (until {x['until']})" if x.get("until") else "")
                                    for st, x in steps if x["status"] == "waived"),
                "record": f"BROKEN: {broken}" if broken else
                          "Intact, not fully signed" if unsigned else
                          "Intact, signed by " + ", ".join(sorted(names)),
            })
    age = ages(noted)
    rows.sort(key=lambda r: (r["deployed_at"], age[r["commit"]]))
    # Only the newest working release is live. Earlier ones were replaced by it.
    working = [r for r in rows if r["outcome"].startswith("Live")]
    for r in working[:-1]:
        r["outcome"] = "Live, checks failed, then replaced" \
            if r["outcome"] == "Live, checks failed" else "Replaced"
    # A plan carried over from an earlier commit doesn't explain the later one.
    first = {}
    for r in rows:
        if r["plan"] and first.setdefault(r["plan"], r["commit"]) != r["commit"]:
            r["intent"] = f"No new plan. Last one: {r['intent']}"
        del r["plan"]
    reach = set(git("rev-list", *covered).splitlines()) if covered else set()
    gaps = []
    for line in git("log", "--first-parent", "--format=%H%x01%cs%x01%ae%x01%s", "HEAD").splitlines():
        sha, day, who, subject = line.split("\x01", 3)
        if since <= day <= until and sha not in reach:
            gaps.append({"commit": sha, "date": day, "author": who, "change": subject})
    return rows, gaps


CSS = """
body{font:15px/1.5 system-ui,sans-serif;color:#1c2430;background:#fff;max-width:1080px;margin:40px auto;padding:0 24px}
h1{font-size:26px;margin:0}h2{font-size:18px;margin:36px 0 8px}p{margin:4px 0}.sub{color:#566070}
dl{display:flex;flex-wrap:wrap;gap:12px 40px;margin:24px 0;padding:16px 0;border:solid #d5dae1;border-width:1px 0}
dl div{min-width:110px}dt{color:#566070;font-size:13px}dd{margin:0;font-size:24px;font-weight:600}
article{border-bottom:1px solid #d5dae1;padding:16px 0;break-inside:avoid}h3{font-size:16px;margin:0 0 6px}
table{border-collapse:collapse;width:100%}td,th{text-align:left;vertical-align:top;padding:3px 16px 3px 0;font-weight:400;overflow-wrap:anywhere}
article th{width:120px;color:#566070}.list th{color:#566070;border-bottom:1px solid #d5dae1}
code{font:13px ui-monospace,monospace}.bad{color:#a3231b;font-weight:600}
"""


def render(project, since, until, rows, gaps):
    esc = lambda v: html.escape(str(v))
    bad = lambda v: f'<span class="bad">{esc(v)}</span>'
    counts = [("Deployments", len(rows)),
              ("Succeeded", sum(r["outcome"] in ("Live", "Replaced") for r in rows)),
              ("Rolled back", sum(r["outcome"] == "Rolled back" for r in rows)),
              ("With a waiver", sum(bool(r["waived"]) for r in rows)),
              ("Without a review", sum(not r["reviewed_by"] for r in rows)),
              ("Not shipped here", len(gaps))]
    out = ["<!DOCTYPE html><html lang=en><meta charset=utf-8>",
           '<meta name=viewport content="width=device-width,initial-scale=1">',
           f"<title>{esc(project)} change report</title><style>{CSS}</style>",
           f"<h1>{esc(project)}: changes to production</h1>",
           f'<p class=sub>{since} to {until} (UTC). Generated by stage8 {__version__} on '
           f"{dt.datetime.now(dt.timezone.utc):%Y-%m-%d %H:%M} UTC.</p><dl>"]
    out += [f"<div><dt>{k}</dt><dd>{v}</dd></div>" for k, v in counts]
    out.append("</dl><h2>Deployments</h2>")
    if not rows:
        out.append("<p>None were recorded in this period.</p>")
    for r in rows:
        fields = [
            ("Outcome", esc(r["outcome"]) if r["outcome"] in ("Live", "Replaced") else bad(r["outcome"])),
            ("Commit", f"<code>{r['commit']}</code>"),
            ("Why", esc(" / ".join(filter(None, [r["ticket"], r["intent"]])) or "Not recorded")),
            ("Author", esc(r["author"])),
            ("Reviewed by", esc(r["reviewed_by"]) if r["reviewed_by"] else bad("No review recorded")),
            ("Deployed by", esc(r["deployed_by"])),
            ("Tests passed", esc(r["tests"] or "None")),
            ("Waived", esc(r["waived"] or "Nothing")),
            ("Record", esc(r["record"]) if "signed by" in r["record"] else bad(r["record"])),
        ]
        out.append(f"<article><h3>{esc(r['deployed_at'][:16].replace('T', ' '))} "
                   f"{esc(r['version'])} {esc(r['change'])}</h3><table>" +
                   "".join(f"<tr><th>{k}</th><td>{v}</td></tr>" for k, v in fields) +
                   "</table></article>")
    out.append("<h2>Commits not shipped through stage8</h2>")
    if gaps:
        out.append("<p>These are on the reported branch but are not part of any recorded "
                   "deployment. They may be waiting to ship, or may have shipped another way.</p>"
                   "<table class=list><tr><th>Date<th>Commit<th>Author<th>Change</tr>")
        out += [f"<tr><td>{g['date']}</td><td><code>{g['commit'][:12]}</code></td>"
                f"<td>{esc(g['author'])}</td><td>{esc(g['change'])}</td></tr>" for g in gaps]
        out.append("</table>")
    else:
        out.append("<p>None. Every commit in this period is part of a recorded deployment.</p>")
    out.append("<h2>What this report can and can't show</h2><p>It lists what stage8 recorded. "
               "It shows that named checks ran and passed, not that those checks were good ones. "
               "Deployments made without stage8 do not appear. To confirm an entry yourself, run "
               "<code>stage8 verify COMMIT --signed</code> in the repository.</p></html>")
    return "\n".join(out)


def cmd_report(a):
    today = dt.datetime.now(dt.timezone.utc).date()
    until = a.until or today
    since = a.since or until - dt.timedelta(days=90)
    if since > until:
        raise Stage8Error("--since is after --until")
    since, until = since.isoformat(), until.isoformat()
    rows, gaps = collect(since, until, a.signers)
    path = Path(START, a.output or f"stage8-report-{since}-to-{until}.html")
    if path.suffix == ".csv":
        with open(path, "w", newline="") as f:
            names = ["deployed_at", "commit", "version", "change", "author", "intent", "ticket",
                     "reviewed_by", "deployed_by", "tier", "outcome", "tests", "waived", "record"]
            w = csv.DictWriter(f, names)
            w.writeheader()
            # A leading quote stops spreadsheets treating commit text as a formula.
            w.writerows({k: "'" + v if isinstance(v, str) and v[:1] in "=+-@" and v else v
                         for k, v in r.items()} for r in rows)
    elif path.suffix == ".json":
        path.write_text(json.dumps({"since": since, "until": until, "deployments": rows,
                                    "not_shipped": gaps}, indent=2))
    elif path.suffix == ".html":
        path.write_text(render(load_config().get("project"), since, until, rows, gaps))
    else:
        raise Stage8Error("the report file must end in .html, .csv or .json")
    print(f"wrote {path.name}: {len(rows)} deployments, {len(gaps)} commits not shipped here")
    return 0


# ---------------------------------------------------------------- dashboard

DASHBOARD = r"""<!DOCTYPE html>
<html lang="en">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>stage8 dashboard</title>
<style>
:root{--page:#f4f6f9;--side:#fbfcfd;--sheet:#fff;--ink:#121a2c;--soft:#5a667c;--rule:#e3e8ef;--line:#2460d8;--tint:#e9f0fd;
--off:#b4bfce;--bad:#c22a1c;--badtint:#fdecea;--back:#8f5500;--backtint:#fdf1dc;--ok:#0b7547;--oktint:#e2f5ec;--open:#f7f9fc;
--shade:0 1px 2px rgba(18,26,44,.05);color-scheme:light}
:root[data-theme=dark]{--page:#0e1422;--side:#121a2a;--sheet:#172033;--ink:#e8edf6;--soft:#9caac0;--rule:#28344b;--line:#79a7ff;--tint:#1d2d50;
--off:#53627c;--bad:#ff9084;--badtint:#43221f;--back:#f2b95f;--backtint:#3d2d12;--ok:#62d29d;--oktint:#163527;--open:#1b263b;--shade:none;color-scheme:dark}
*{box-sizing:border-box}
body{margin:0;background:var(--page);color:var(--ink);font:15px/1.5 "Segoe UI Variable Text","Segoe UI",-apple-system,Inter,Roboto,"Helvetica Neue",sans-serif;display:grid;grid-template-columns:256px minmax(0,1fr);min-height:100vh}
a{color:var(--line);text-underline-offset:3px;text-decoration-thickness:1px}
button,input,select{font:inherit;color:inherit}
:focus-visible{outline:2px solid var(--line);outline-offset:2px}
h1,h2,h3{letter-spacing:-.015em;line-height:1.2}
/* sidebar */
.side{background:var(--side);border-right:1px solid var(--rule);position:sticky;top:0;height:100vh;display:flex;flex-direction:column;padding:20px 12px 14px;gap:20px}
.brand{display:flex;align-items:center;gap:10px;font-size:19px;font-weight:700;letter-spacing:-.02em;padding:0 10px;margin:0}
.brand svg{width:26px;height:26px}
.side nav{display:grid;gap:2px}
.side nav a{padding:8px 10px;border-radius:8px;text-decoration:none;color:var(--soft);font-weight:500}
.side nav a:hover,.jump button:hover{background:var(--page)}
.side nav a[aria-current]{background:var(--tint);color:var(--line);font-weight:600}
.jump{overflow-y:auto;flex:1;min-height:0;margin:0 -4px;padding:0 4px}
.folder{width:17px;height:17px;flex:none;fill:none;stroke:var(--soft);stroke-width:1.6;stroke-linejoin:round}
.group .folder{align-self:center;width:20px;height:20px}
.jump .fold-er{font-weight:600}.jump .fold-er small{margin-left:auto;color:var(--soft);font-weight:400}
.jump .fold-er[aria-expanded=false] .folder{fill:var(--off)}.jump .in{padding-left:30px}
.jump button{display:flex;align-items:center;gap:10px;width:100%;border:0;background:none;text-align:left;padding:6px 10px;border-radius:8px;cursor:pointer}
.jump button span{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.dot{flex:none;width:9px;height:9px;border-radius:50%;background:var(--off)}
.dot.live{background:var(--ok)}.dot.good{background:var(--line)}.dot.bad{background:var(--bad)}.dot.back{background:var(--back)}
.foot{border-top:1px solid var(--rule);padding:12px 10px 0;font-size:13px;color:var(--soft);display:grid;gap:8px}
.foot p{margin:0;overflow-wrap:anywhere}.foot b{color:var(--ink);font-weight:600}
.foot button{justify-self:start;border:1px solid var(--rule);background:var(--sheet);border-radius:8px;padding:5px 12px;cursor:pointer;color:var(--ink)}
/* page */
.body{padding:28px 32px 48px;max-width:1280px;width:100%;margin:0 auto}
.top h1{font-size:28px;margin:0}.top p{margin:4px 0 20px;color:var(--soft)}
.filters{display:flex;flex-wrap:wrap;gap:10px;align-items:center;margin-bottom:22px}
.filters[hidden],.key[hidden]{display:none}
.filters input,.filters select,.filters #clear{height:40px;border:1px solid var(--rule);background:var(--sheet);border-radius:10px;padding:0 12px;box-shadow:var(--shade)}
.filters input{flex:1 1 140px;min-width:0}.filters select{max-width:128px}
.filters #clear{color:var(--line);font-weight:600;cursor:pointer}
.tabs{display:flex;background:var(--rule);border-radius:10px;padding:3px;max-width:100%;overflow-x:auto}
.tabs button{border:0;background:none;border-radius:8px;height:34px;padding:0 10px;color:var(--soft);cursor:pointer;white-space:nowrap}
.tabs button[aria-pressed=true]{background:var(--sheet);color:var(--ink);font-weight:600;box-shadow:var(--shade)}
.tabs small{font-size:13px;margin-left:5px;opacity:.8}
.hide{position:absolute;width:1px;height:1px;overflow:hidden;clip-path:inset(50%)}
.group{font-size:18px;margin:30px 2px 12px;display:flex;gap:10px;align-items:baseline}
.group span{font-size:14px;font-weight:400;color:var(--soft);letter-spacing:0}
.project,.empty{background:var(--sheet);border:1px solid var(--rule);border-radius:14px;box-shadow:var(--shade);margin-bottom:20px;scroll-margin-top:16px}
.project{padding:22px 24px 10px}.empty{padding:28px 24px;margin:0;color:var(--soft)}
.head{display:flex;flex-wrap:wrap;gap:6px 12px;align-items:center;margin-bottom:16px}
.head h2{font-size:22px;margin:0;overflow-wrap:anywhere}
.head p{margin:0;color:var(--soft);overflow-wrap:anywhere}
.head p.live{flex-basis:100%;color:var(--ink);display:flex;flex-wrap:wrap;gap:4px 10px;align-items:center}
.head .meta{flex-basis:100%;font-size:13.5px}
.head p.down{color:var(--bad)}.head .repo{flex-basis:100%;margin-top:-6px;font-size:14px}.head .repo a{color:var(--soft);text-decoration-color:var(--off)}.head .repo a:hover{color:var(--line)}
.head .warn{color:var(--back)}.head .role{flex-basis:100%;color:var(--ink)}
.pill{display:inline-block;border-radius:99px;padding:2px 10px;font-size:13px;font-weight:600;background:var(--page);color:var(--soft);white-space:nowrap}
.pill.live{background:var(--oktint);color:var(--ok)}.pill.good,.pill.busy{background:var(--tint);color:var(--line)}
.pill.bad{background:var(--badtint);color:var(--bad)}.pill.back{background:var(--backtint);color:var(--back)}
.who{flex:none;display:inline-grid;place-items:center;width:34px;height:34px;border-radius:50%;font-weight:600;font-size:13px;line-height:1;background:hsl(var(--h) 55% 90%);color:hsl(var(--h) 60% 28%)}
[data-theme=dark] .who{background:hsl(var(--h) 32% 28%);color:hsl(var(--h) 70% 86%)}
.faces{display:flex}.faces .who+.who{margin-left:-7px;box-shadow:0 0 0 2px var(--sheet)}
.who.s{width:24px;height:24px;font-size:10.5px}.who.none{background:none;border:1.5px dashed var(--off);color:var(--soft)}
.grid{display:grid;grid-template-columns:minmax(0,40fr) minmax(0,60fr);column-gap:16px;align-items:center}
.stations{display:grid;grid-template-columns:repeat(8,1fr);text-align:center}
.names{color:var(--soft);font-size:13px;padding-bottom:10px;border-bottom:1px solid var(--rule);align-items:end}
.names .stations>span{display:grid;justify-items:center;gap:6px}
.release{border-bottom:1px solid var(--rule)}.release:last-of-type{border-bottom:0}
.row{width:calc(100% + 24px);margin:0 -12px;padding:12px;border:0;border-radius:10px;background:none;text-align:left;cursor:pointer;transition:background .12s}
.row:hover{background:var(--open)}
.what{border:0;background:none;padding:0;text-align:left;cursor:pointer;border-radius:8px;width:100%;display:grid;grid-template-columns:auto minmax(0,1fr);gap:0 12px;align-items:center}
.what b{display:block;font-weight:600;overflow-wrap:anywhere}
.what .sub{display:flex;flex-wrap:wrap;gap:4px 10px;align-items:center;color:var(--soft);font-size:13.5px;margin-top:4px}
/* The track: a line that runs as far as the commit got. */
.track{position:relative;align-items:center;padding:6px 0 10px}
.stop{position:relative;height:24px;display:grid;place-items:center;grid-row:1}
.ref{grid-row:2;font-size:12px;line-height:1.3;color:var(--soft);padding:5px 2px 0;align-self:start;overflow:hidden;text-overflow:ellipsis}
.ref a{color:inherit;text-decoration-color:var(--off)}.ref a:hover{color:var(--line);text-decoration-color:currentColor}
button.stop{border:0;background:none;padding:0;cursor:pointer;width:100%}
button.stop i{transition:box-shadow .12s}button.stop:hover i{box-shadow:0 0 0 4px var(--tint)}
button.stop.chosen i{box-shadow:0 0 0 3px var(--sheet),0 0 0 5px var(--line)}button.stop.failed.chosen i{box-shadow:0 0 0 3px var(--sheet),0 0 0 5px var(--bad)}
button.stop:focus-visible{outline-offset:0;border-radius:8px}
.stop::before{content:"";position:absolute;top:10.5px;left:-50%;width:100%;height:3px;background:var(--rule)}
.stop:first-child::before{display:none}.reached::before{background:var(--line)}
.stop i{position:relative;z-index:1;width:14px;height:14px;border-radius:50%;background:var(--sheet);border:3px solid var(--off);display:grid;place-items:center}
.passed i{background:var(--line);border:0;width:20px;height:20px}
.passed i::after{content:"";width:5px;height:9px;border:solid var(--sheet);border-width:0 2px 2px 0;transform:translateY(-1px) rotate(45deg)}
.noop i,.waived i{border-color:var(--line)}.waived i{border-style:dotted;width:18px;height:18px}
.missed i{width:8px;height:8px;border-width:2px}
.failed i{width:22px;height:22px;border:0;background:var(--bad)}
.failed i::before,.failed i::after{content:"";position:absolute;width:11px;height:2.5px;border-radius:2px;background:var(--sheet);transform:rotate(45deg)}
.failed i::after{transform:rotate(-45deg)}
.running i{border-color:var(--line);width:20px;height:20px;border-right-color:transparent;animation:turn 1s linear infinite}
@keyframes turn{to{transform:rotate(1turn)}}
.track.undone{padding-top:26px}
.return{grid-row:1;align-self:start;height:18px;margin-top:-18px;border:3px solid var(--back);border-bottom:0;border-radius:12px 12px 0 0;position:relative}
.return::before{content:"";position:absolute;left:-8px;bottom:-5px;border:6.5px solid transparent;border-top:8px solid var(--back);border-bottom:0}
/* details */
.fold{display:grid;grid-template-rows:0fr;transition:grid-template-rows .22s ease}
.fold>div{overflow:hidden;visibility:hidden;transition:visibility .22s}
.fold.on{grid-template-rows:1fr}.fold.on>div{visibility:visible}
.details{background:var(--open);border-radius:10px;padding:18px;margin:2px 0 14px;display:grid;grid-template-columns:minmax(0,40fr) minmax(0,60fr);gap:20px 16px}
.bar-top{grid-column:1/-1;display:flex;flex-wrap:wrap;gap:8px 12px;align-items:center}
.details .bar-top h3{margin:0;padding:0;line-height:1.3;font-size:17px}.bar-top h3::first-letter{text-transform:uppercase}.bar-top .aside{color:var(--soft)}
.turn{margin-left:auto;display:flex;flex-wrap:wrap;gap:6px}
.turn button{border:1px solid var(--rule);background:var(--sheet);border-radius:8px;padding:4px 12px;cursor:pointer}
.turn button:hover:not(:disabled){border-color:var(--line);color:var(--line)}.turn button:disabled{color:var(--off);cursor:default}
.steps.plain li{grid-template-columns:1fr auto}
/* availability */
.soft{color:var(--soft)}.line{display:block}
.project .hours h3{margin:0}.project .hours>h3{margin:26px 0 4px}
.calbar{display:flex;flex-wrap:wrap;align-items:center;gap:8px 14px;margin:16px 0 12px}
.hours .turn button,.desk button,.person .turn button{border:1px solid var(--rule);background:var(--sheet);border-radius:8px;padding:4px 12px;cursor:pointer}
.hours button:disabled{color:var(--off);cursor:default}
.desk button.go{background:var(--line);border-color:var(--line);color:var(--sheet);font-weight:600}.desk button.go:disabled{background:var(--rule);border-color:var(--rule);color:var(--soft)}
.chips{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-bottom:12px}
.chips button{display:flex;align-items:center;gap:7px;border:1px solid var(--rule);background:none;border-radius:99px;padding:3px 12px 3px 4px;cursor:pointer}
.chips button[aria-pressed=true]{border-color:var(--line);background:var(--tint)}
.calsplit{display:grid;grid-template-columns:minmax(0,1fr) 316px;gap:24px;align-items:start}
.cal{display:grid;grid-template-columns:48px repeat(7,minmax(0,1fr));gap:3px;user-select:none}
.cal .day{text-align:center;font-size:13px;color:var(--soft);padding-bottom:4px}.cal .today{color:var(--line);font-weight:700}
.cal .hour{font-size:12px;color:var(--soft);text-align:right;padding-right:6px;font-variant-numeric:tabular-nums}
.cell{height:30px;border:0;border-radius:5px;padding:0 5px;min-width:0;overflow:hidden;cursor:pointer;font-size:13px;background:color-mix(in srgb,var(--line) var(--heat,0%),var(--open));box-shadow:inset 0 0 0 1px var(--rule)}
.cell.full{color:var(--sheet);font-weight:600}
.cell.has{background:var(--backtint);color:var(--back);font-weight:600;font-size:12px}.cell.has span{display:block;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.cell.mine{border-left:4px solid var(--ok)}.cell.past{opacity:.45}
.cell.picked{outline:2px solid var(--ink);outline-offset:-2px}.cell:focus-visible{outline:3px solid var(--ink);outline-offset:0}
.calkey{display:flex;flex-wrap:wrap;align-items:center;gap:6px;margin:0;font-size:13px}.calkey i{width:16px;height:16px;border-radius:4px;box-shadow:inset 0 0 0 1px var(--rule)}.calkey i+*{margin:0}.calkey i:not(:first-child){margin-left:10px}
.k1{background:color-mix(in srgb,var(--line) 28%,var(--open))}.k2{background:var(--line)}.k3{background:var(--backtint)}.k4{border-left:4px solid var(--ok)}
.desk{background:var(--open);border-radius:12px;padding:18px;display:grid;gap:12px}.desk p{margin:0}.desk form{display:grid;gap:12px;border-top:1px solid var(--rule);padding-top:16px}
.desk label{display:grid;gap:3px;min-width:0}.desk .soft{font-size:13px}.desk input[type=text],.desk select{width:100%;min-width:0;height:36px;border:1px solid var(--rule);border-radius:8px;background:var(--sheet);padding:0 9px}
.desk .pair{display:grid;grid-template-columns:1fr 1fr;gap:10px}.desk button{min-height:36px;padding-inline:8px}
.who-free{list-style:none;margin:0;padding:0;display:grid;gap:7px}.who-free li,.desk .who-free label{display:flex;align-items:center;gap:8px;flex:1}.who-free .is{margin-left:auto;font-size:13px;color:var(--soft);text-align:right}
.who-free .ok{color:var(--ok)}.who-free .bad{color:var(--bad)}.who-free .back{color:var(--back)}
@media(max-width:1100px){.calsplit{grid-template-columns:minmax(0,1fr)}}
@media(max-width:760px){.cal{grid-template-columns:38px repeat(7,minmax(0,1fr));gap:2px}.cal .day,.cal .hour{font-size:11px;padding-right:2px}.cell{padding:0 2px;height:34px}.cell.has{font-size:10px}}
dl{margin:0}dt{color:var(--soft);font-size:13px}dd{margin:0 0 12px;overflow-wrap:anywhere}
.steps{margin:0;padding:0;list-style:none}
.steps li{display:grid;grid-template-columns:76px 1fr auto;gap:0 12px;padding:4px 0}
.steps .stage{color:var(--soft)}.steps .no{color:var(--bad);font-weight:600}
pre{grid-column:1/-1;margin:8px 0;padding:14px;border-radius:8px;background:var(--badtint);overflow:auto;max-height:280px;font:13px/1.55 ui-monospace,Consolas,monospace;white-space:pre-wrap;overflow-wrap:anywhere}
.wide{overflow-x:auto}
.views{display:flex;gap:22px;border-bottom:1px solid var(--rule);margin:0 0 16px;overflow-x:auto}
.views button{border:0;background:none;padding:8px 0 10px;color:var(--soft);cursor:pointer;border-bottom:2px solid transparent;margin-bottom:-1px;white-space:nowrap}
.views button:hover{color:var(--ink)}
.views button[aria-selected=true]{color:var(--ink);font-weight:600;border-color:var(--line)}
.views :focus-visible{outline-offset:-2px}
.pill.tier{background:var(--tint);color:var(--line)}
.pill.on{background:var(--oktint);color:var(--ok)}.pill.offline{background:var(--badtint);color:var(--bad)}
.people{display:grid;gap:8px}.people>span{display:flex;gap:10px;align-items:center}
.does{color:var(--soft);margin-left:8px}
.does::before{content:"";display:inline-block;width:1px;height:.8em;background:var(--off);margin-right:8px;vertical-align:-.05em}
h2+.does{margin-left:0}
.brief{max-width:74ch;padding-bottom:12px}.brief h3{margin:22px 0 6px}.brief p{margin:0 0 10px}
.brief ul{margin:0 0 10px;padding-left:22px}.brief li{margin:4px 0}
.brief .todo{list-style:none;padding:0}.brief .todo li{display:flex;flex-wrap:wrap;gap:4px 10px;align-items:center;padding:7px 0;border-bottom:1px solid var(--rule);margin:0}
.brief .todo li:last-child{border:0}.brief .todo li>span:nth-child(2){flex:1 1 200px}
.box{flex:none;width:18px;height:18px;border-radius:5px;border:2px solid var(--off);display:inline-grid;place-items:center}
.box.done{background:var(--ok);border-color:var(--ok)}
.box.done::after{content:"";width:4px;height:8px;border:solid var(--sheet);border-width:0 2px 2px 0;transform:translateY(-1px) rotate(45deg)}
.brief code{font:13px ui-monospace,Consolas,monospace;background:var(--page);border-radius:4px;padding:1px 5px}
.bar{height:6px;border-radius:9px;background:var(--rule);overflow:hidden;max-width:320px;margin:4px 0 16px}.bar i{display:block;height:100%;background:var(--ok)}
table{border-collapse:collapse;width:100%;min-width:600px}
th,td{text-align:left;vertical-align:top;padding:10px 16px 10px 0;border-bottom:1px solid var(--rule);font-weight:400}
tr:last-child>*{border-bottom:0}thead tr:last-child>*{border-bottom:1px solid var(--rule)}
thead th{color:var(--soft);font-size:13px}tbody th{font-weight:600}
td div+div{margin-top:6px}.nobody{color:var(--back)}
.cmd{display:block;color:var(--soft);font:13px/1.45 ui-monospace,Consolas,monospace;overflow-wrap:anywhere}
small{font-size:13px}.wide small{display:block;font-weight:400;color:var(--soft)}
.person{margin:0;padding:0;list-style:none}
.person li{display:flex;flex-wrap:wrap;gap:4px 14px;align-items:center;padding:12px 0;border-bottom:1px solid var(--rule)}
.person li:last-child{border-bottom:0}
.person .pill{min-width:82px;text-align:center}.person .main{flex:1 1 260px;overflow-wrap:anywhere}.person .aside{color:var(--soft)}
.project h3{font-size:17px;margin:28px 0 8px}
.needs{display:flex;flex-wrap:wrap;gap:6px;margin-top:8px}
.note{color:var(--soft);padding:4px 0 12px;margin:8px 0}
.key{display:flex;flex-wrap:wrap;gap:6px 22px;color:var(--soft);font-size:13.5px;padding:0 2px}
.key>span{display:inline-flex;align-items:center;gap:8px}.key .stop{width:22px}.key .stop::before{display:none}
@media(max-width:900px){body{display:block}.side{position:static;height:auto;flex-direction:row;flex-wrap:wrap;align-items:center;gap:8px 16px;padding:12px 16px;border-right:0;border-bottom:1px solid var(--rule)}
.side nav{display:flex}.jump{display:none}.brand{padding:0}.foot{border:0;padding:0;flex-basis:100%;display:flex;flex-wrap:wrap;align-items:center;gap:4px 14px}.body{padding:20px 16px 40px}}
@media(max-width:760px){.ref{font-size:10px;padding-inline:1px}.grid,.details{grid-template-columns:minmax(0,1fr)}.names{display:none}.track{margin-top:10px}.project{padding:18px 16px 8px}.filters select{flex:1 1 130px}}
@media(prefers-reduced-motion:reduce){.running i{animation:none}.fold,.fold>div,.row{transition:none}}
</style>
<script>
// Before anything is drawn, so the page never flashes the wrong colours.
try { document.documentElement.dataset.theme = localStorage.getItem("stage8-theme") || ""; } catch {}
if (!document.documentElement.dataset.theme) document.documentElement.dataset.theme = matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
</script>
<aside class="side">
<p class="brand"><svg viewBox="0 0 26 26" aria-hidden="true"><rect width="26" height="26" rx="7" fill="var(--line)"/><path d="M5 10h16M21 10v4a3 3 0 0 1-3 3h-4" fill="none" stroke="var(--sheet)" stroke-width="2"/><g fill="var(--sheet)"><circle cx="6" cy="10" r="2.6"/><circle cx="13" cy="10" r="2.6"/><circle cx="20" cy="10" r="2.6"/><path d="M15 13.6v6.8L10.6 17z"/></g></svg>stage8</p>
<nav aria-label="Pages"><a href="#/" id="nav-projects">Projects</a><a href="#/people" id="nav-people">People</a></nav>
<div class="jump" id="jump" role="navigation" aria-label="Go to a project"></div>
<div class="foot"><p id="folder"></p><p id="sync"></p><button type="button" id="theme"></button></div>
</aside>
<div class="body">
<header class="top"><h1 id="title">Projects</h1><p id="sum" role="status"></p></header>
<form class="filters" id="filters" role="search">
<label class="hide" for="q">Search</label><input id="q" type="search" placeholder="Search" title="Projects, commits, tickets or tools" autocomplete="off">
<div class="tabs" id="tabs" role="group" aria-label="Status"></div>
<label class="hide" for="g">Group</label><select id="g"></select>
<label class="hide" for="tier">Tier</label><select id="tier"></select>
<label class="hide" for="who">Person</label><select id="who"></select>
<button type="reset" id="clear" hidden>Clear filters</button>
</form>
<main id="main"></main>
<div class="key" id="key" aria-hidden="true">
<span class="passed"><span class="stop"><i></i></span>Passed</span>
<span class="noop"><span class="stop"><i></i></span>Nothing needed</span>
<span class="waived"><span class="stop"><i></i></span>Skipped with a reason</span>
<span class="failed"><span class="stop"><i></i></span>Failed</span>
<span class="missed"><span class="stop"><i></i></span>Not reached</span>
</div>
</div>
<script id="data" type="application/json">@DATA@</script>
<script>
const first = JSON.parse(document.getElementById("data").textContent), open = new Set();
const WORDS = {passed:"passed",noop:"nothing needed",waived:"skipped with a reason",failed:"failed",running:"running",missed:"not reached"};
function el(tag, cls, ...kids) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  n.append(...kids.filter(k => k !== "" && k != null));
  return n;
}
function link(text, url) {
  if (!/^https?:\/\//.test(url || "")) return text;
  const a = el("a", "", text);
  a.href = url; a.target = "_blank"; a.rel = "noopener noreferrer";
  return a;
}
const ago = t => {
  const m = Math.round((Date.now() - new Date(t)) / 60000);
  return m < 1 ? "just now" : m < 60 ? `${m} min ago` : m < 1440 ? `${Math.round(m / 60)}h ago` : when(t);
};
function time(t) { const n = el("time", "", ago(t)); n.dateTime = t; n.title = when(t); return n; }
// The same person always gets the same colour.
function face(name, size) {
  const n = el("span", "who" + (size ? " " + size : "") + (name ? "" : " none"), name ? name.split(/[\s._-]+/).filter(Boolean).slice(0, 2).map(w => w[0].toUpperCase()).join("") : "?");
  n.style.setProperty("--h", [...(name || "")].reduce((h, c) => (h * 31 + c.charCodeAt(0)) % 360, 7));
  n.setAttribute("aria-hidden", "true");
  return n;
}
const when = t => new Date(t).toLocaleString(undefined, {day:"numeric", month:"short", hour:"2-digit", minute:"2-digit"});
const took = ms => ms == null ? "" : ms < 1000 ? "" : ms < 60000 ? Math.round(ms / 1000) + "s" : Math.floor(ms / 60000) + "m " + Math.round(ms % 60000 / 1000) + "s";

function track(r, stages, id) {
  const t = el("div", "stations track"), said = [];
  let last = -1;
  stages.forEach((s, i) => { if (r.stages[s]) last = i; });
  stages.forEach((s, i) => {
    const status = (r.stages[s] || {}).status || "missed";
    const stop = el("button", `stop ${status}${i <= last ? " reached" : ""}`, el("i"));
    stop.style.gridColumn = i + 1;
    stop.type = "button"; stop.id = `${id}-${s}`; stop.dataset.stage = s;
    stop.title = `${s}: ${WORDS[status] || status}. Open this checkpoint`;
    stop.setAttribute("aria-label", `${s} checkpoint: ${WORDS[status] || status}`);
    t.append(stop);
    said.push(`${s}: ${WORDS[status] || status}`);
    const ref = (r.stages[s] || {}).ref || {};
    if (ref.text) {
      const at = el("span", "ref", link(ref.text, ref.url)), on = r.stages[s].ran_on || {};
      at.style.gridColumn = i + 1;
      at.title = [`${s}: ${ref.all || ref.text}`, on.name && `ran on ${on.name}`, r.stages[s].at && when(r.stages[s].at)].filter(Boolean).join(", ");
      if (at.firstChild.setAttribute) at.firstChild.setAttribute("aria-label", `Open ${s}: ${ref.all || ref.text}`);
      t.append(at);
    }
  });
  const deploy = stages.indexOf("deploy");
  if (r.back === "rolled_back" && last > deploy) {
    const span = last - deploy + 1, u = el("span", "return");
    u.style.gridColumn = `${deploy + 1} / ${last + 2}`;
    u.style.marginInline = `calc(${50 / span}% - 1.5px)`;
    u.title = "The previous version was put back";
    t.classList.add("undone");
    t.append(u);
  }
  t.setAttribute("role", "group");
  t.setAttribute("aria-label", said.join(", ") + (r.back === "rolled_back" ? ", then rolled back" : ""));
  return t;
}

function climb(p) {
  if (!p.earned) return el("p", "note", `This project earns a tier when a run finishes all eight stages. It is set up for tier ${p.tier}.`);
  const now = `The latest finished run met tier ${p.earned}, ${TIERS[p.earned].toLowerCase()}.`;
  if (p.earned === 3) return el("p", "note", now);
  const box = el("div", "note", now + " " + (p.tier > p.earned ? `It is now set up for tier ${p.tier}, but no run has finished at that level yet. ` : "") + `To reach tier ${p.earned + 1}, ${TIERS[p.earned + 1].toLowerCase()}, a run also needs:`);
  box.append(el("span", "needs", ...p.lacks.map(x => el("span", "pill", x))));
  return box;
}
function team(p, stages) {
  const rows = el("tbody");
  for (const s of stages) {
    const x = p.tooling[s], checks = el("td"), tools = el("td");
    for (const t of x.steps) {
      checks.append(el("div", "", t.name, t.home && t.tools[0] === "stage8" ? " " : "", t.home && t.tools[0] === "stage8" ? link("Open", t.home) : "", t.command ? el("span", "cmd", t.command) : ""));
      const names = t.tools.length ? t.tools : t.home ? [new URL(t.home).hostname] : [];
      names.forEach((n, i) => {
        const had = [...tools.children].find(c => c.textContent === n), url = i === names.length - 1 && n !== "stage8" ? t.home : "";
        if (!had) tools.append(el("div", "", link(n, url)));
        else if (url && !had.querySelector("a")) had.replaceChildren(link(n, url));
      });
    }
    for (const n of x.waived) checks.append(el("div", "", n + " (skipped with a reason)"));
    if (!checks.children.length) checks.append("Nothing needed");
    if (!tools.children.length) tools.append(x.steps.length ? "Own script" : "None");
    rows.append(el("tr", "", el("th", "", s), el("td", "", x.owners.length ? el("div", "people", ...x.owners.map(o => { const n = who_is(o); return el("span", "", face(n, "s"), named(p, n)); })) : el("span", "nobody", "Nobody assigned")), tools, checks));
  }
  return el("div", "wide", el("table", "", el("thead", "", el("tr", "", ...["Stage", "Looked after by", "Tools", "Checks"].map(h => el("th", "", h)))), rows));
}
const title = (p, n) => (Object.entries(p.roles_by || {}).find(([k]) => who_is(k) === n) || [])[1] || "";
// A person's name with what they do beside it.
const TIERS = {1: "Startup", 2: "Growing team", 3: "Enterprise"};
const does = t => t ? el("span", "does", t) : "";
const named = (p, x) => el("span", "named", person(x), does(title(p, who_is(x))));
// The same inside a sentence, where brackets read better.
const said = (p, x) => { const t = title(p, who_is(x)); return el("span", "", person(x), t ? ` (${t})` : ""); };
const listed = (p, xs) => el("span", "", ...xs.flatMap((x, i) => i ? [i === xs.length - 1 ? " and " : ", ", said(p, x)] : [said(p, x)]));
const all = (p, xs) => el("span", "", ...xs.flatMap((x, i) => i ? [", ", named(p, x)] : [named(p, x)]));

// A small, safe part of Markdown: headings, lists, ticks, bold, code and links.
function inline(text) {
  const out = [];
  let rest = text;
  for (let m; (m = /\*\*(.+?)\*\*|`([^`]+)`|\[([^\]]+)\]\((https?:[^\s)]+)\)|(https?:\/\/[^\s<>)]+)/.exec(rest));) {
    out.push(rest.slice(0, m.index), m[1] ? el("b", "", m[1]) : m[2] ? el("code", "", m[2]) : link(m[3] || m[5], m[4] || m[5]));
    rest = rest.slice(m.index + m[0].length);
  }
  return [...out, rest];
}
const TODO = /^\s*[-*] \[([ xX])\] (.*)/;
function progress(p) {
  const all = p.brief.split("\n").map(l => TODO.exec(l)).filter(Boolean);
  return {all: all.length, done: all.filter(m => m[1] !== " ").length};
}
function brief(p) {
  if (!p.brief.trim()) return el("p", "note", "No brief yet. Run stage8 brief in this project to write down what it is for and what it must do.");
  const box = el("div", "brief"), n = progress(p);
  let list = null, para = null;
  const tickets = [...new Set(p.releases.map(r => r.ticket).filter(t => t.length > 2))];
  if (n.all) {
    const bar = el("i"); bar.style.width = 100 * n.done / n.all + "%";
    box.append(el("b", "", `${n.done} of ${plural(n.all, "requirement")} done`), el("div", "bar", bar));
  }
  for (const line of p.brief.split("\n")) {
    const head = /^#{1,6} (.*)/.exec(line), todo = TODO.exec(line), item = /^\s*(?:[-*]|\d+\.) (.*)/.exec(line);
    if (!line.trim()) { para = null; continue; }
    if (head) { box.append(el("h3", "", ...inline(head[1]))); list = para = null; continue; }
    if (todo || item) {
      const kind = todo ? "todo" : "";
      if (!list || list.className !== kind) box.append(list = el("ul", kind));
      if (todo) {
        const t = tickets.find(t => new RegExp("(^|[^\\w-])" + t.replace(/[^\w]/g, "\\$&") + "($|[^\\w-])").test(todo[2])), mine = p.releases.filter(r => r.ticket === t), out = t && mine.some(r => r.result === "Live" || r.result === "Replaced"), at = t && (out ? {tone: "on", result: "Shipped"} : mine.find(r => r.tone !== "idle") || mine[0]), tick = el("span", "box" + (todo[1] !== " " ? " done" : ""));
        tick.setAttribute("role", "img"); tick.setAttribute("aria-label", todo[1] !== " " ? "Done" : "Not done");
        list.append(el("li", "", tick, el("span", "", ...inline(todo[2])), at ? el("span", "pill " + at.tone, at.result) : ""));
      } else list.append(el("li", "", ...inline(item[1])));
      para = null; continue;
    }
    list = null;
    if (para) para.append(" ", ...inline(line)); else box.append(para = el("p", "", ...inline(line)));
  }
  return box;
}

function checkLine(x, label) {
  const bad = x.status === "failed";
  const text = x.status === "waived" ? `${x.name} skipped: ${x.reason}${x.until ? ` (until ${x.until})` : ""}` : `${x.name} ${bad ? "failed" : "passed"}${(x.tools || []).length ? ` (${x.tools.join(", ")})` : ""}`;
  const li = el("li", "", el("span", "stage", label), el("span", bad ? "no" : "", text, x.link ? " " : "", x.link ? link("Open", x.link) : ""), el("span", "stage", took(x.ms)));
  if (bad) li.append(el("pre", "", [x.log, x.error].filter(Boolean).join("\n")));
  return li;
}

// A checkpoint is one stage of one run: the smallest complete piece of a delivery.
function checkpoint(r, s, stages, p, go) {
  const x = r.stages[s], status = x ? x.status : "missed", back = x && x.back, now = p.tooling[s] || {owners: [], steps: []};
  const tone = back ? "back" : {passed: "good", failed: "bad", running: "busy"}[status] || "", word = back ? (r.back === "rolled_back" ? "Rolled back" : "Rollback failed") : WORDS[status] || status;
  const facts = el("dl"), on = (x && x.ran_on) || {}, ref = (x && x.ref) || {}, owners = x ? (x.owner || "").split(", ").filter(Boolean) : now.owners;
  for (const [k, v] of [["For the run", r.change], ["Looked after by", owners.length ? all(p, owners) : "Nobody assigned"],
      ["Run by", x && x.ran_by ? named(p, x.ran_by) : ""], ["Ran on", on.name ? link(on.name, on.url) : ""],
      ["See it", ref.url ? link(ref.all || ref.text, ref.url) : ""], ["When", x && x.at ? when(x.at) : ""], ["Booked", booked(p, b => b.run === r.sha && b.stage === s)]])
    if (v) facts.append(el("dt", "", k), el("dd", "", v));
  const list = el("ul", "steps plain"), i = stages.indexOf(s);
  if (!x) {
    list.append(el("li", "", el("span", "", `This run hasn't reached ${s}.` + (now.steps.length ? " When it does, these checks will run:" : ""))));
    now.steps.forEach(t => list.append(el("li", "", el("span", "stage", t.name + (t.tools.length ? ` (${t.tools.join(", ")})` : "")))));
  } else {
    x.steps.forEach(t => { const li = checkLine(t, ""); li.firstChild.remove(); list.append(li); });
    if (x.error && !x.steps.some(t => t.status === "failed")) list.append(el("li", "", el("span", "no", x.error)));
    if (!x.steps.length && !x.error) list.append(el("li", "", el("span", "", status === "running" ? "Running now" : "Nothing is needed here at this tier.")));
    if (back) list.append(el("li", "", el("span", r.back === "rolled_back" ? "" : "no", r.back === "rolled_back" ? "A later checkpoint failed, so the previous version was put back" : "Rolling back failed: the live site needs attention now")));
  }
  const b = (text, to, off) => { const n = el("button", "", text); n.type = "button"; n.disabled = !!off; n.onclick = () => go(to); return n; };
  return el("div", "details point",
    el("div", "bar-top", el("h3", "", `${s} checkpoint`), el("span", "pill " + tone, word[0].toUpperCase() + word.slice(1)), el("span", "aside", `${i + 1} of ${stages.length}`),
      el("span", "turn", b("Previous", stages[i - 1], i === 0), b("Next", stages[i + 1], i === stages.length - 1), b("Open whole run", ""))),
    facts, list);
}

function details(r, stages, p) {
  const facts = el("dl"), runners = [...new Set(stages.map(s => (r.stages[s] || {}).ran_by).filter(Boolean))];
  for (const [k, v, url] of [["Why", r.intent || (r.ticket ? "" : "No plan recorded")], ["Ticket", r.ticket, r.ticket_link],
      ["Author", named(p, r.author)], ["Reviewed by", r.reviewed_by ? all(p, r.reviewed_by.split(", ")) : "No review recorded"],
      ["Run by", runners.length ? all(p, runners) : ""], ["Version", r.version], ["Booked", booked(p, b => b.run === r.sha)], ["Record", r.record], ["Commit", r.sha, r.commit_link]])
    if (v) facts.append(el("dt", "", k), el("dd", "", typeof v === "string" ? link(v, url) : v));
  const list = el("ul", "steps");
  for (const s of stages) {
    const stage = r.stages[s];
    if (!stage) continue;
    if (!stage.steps.length) list.append(el("li", "", el("span", "stage", s), el("span", "", stage.error || WORDS[stage.status] || "")));
    const on = stage.ran_on || {}, ref = stage.ref || {}, bits = [];
    if (stage.owner) bits.push(el("span", "", "Looked after by ", listed(p, stage.owner.split(", "))));
    if (runners.length > 1 && stage.ran_by) bits.push(el("span", "", "run by ", said(p, stage.ran_by)));
    if (on.name) bits.push(el("span", "", "ran on ", link(on.name, on.url)));
    const who = bits.length;
    if (who && stage.steps.length) list.append(el("li", "", el("b", "", s), el("span", "stage", ...bits.flatMap((b, i) => i ? [", ", b] : [b])), ref.url ? link(ref.text, ref.url) : ""));
    stage.steps.forEach((x, i) => list.append(checkLine(x, i || who ? "" : s)));
    if (stage.error && stage.steps.length && !stage.steps.some(x => x.status === "failed"))
      list.append(el("li", "", el("span"), el("span", "no", stage.error)));
  }
  if (!list.children.length) list.append(el("li", "", el("span", "stage", ""), el("span", "", "Run `stage8 run` in this project to start.")));
  if (r.back) list.append(el("li", "", el("span", "stage", "deploy"), el("span", r.back === "rolled_back" ? "" : "no", r.back === "rolled_back" ? "rolled back to the previous version" : "rollback failed: the live site needs attention now")));
  return el("div", "details", facts, list);
}

const $ = id => document.getElementById(id), plural = (n, w) => `${n} ${w}${n === 1 ? "" : "s"}`;
let latest;

// Records name people by email in some places and by name in others: join them up.
let known = {};
const who_is = x => { const n = known[(x || "").toLowerCase()] || x; return known[(n || "").toLowerCase()] || n; };
function learn(projects) {
  known = {};
  const add = (k, n) => { k = (k || "").toLowerCase(); if (k && !known[k]) known[k] = n; };
  for (const p of projects) for (const [n, also] of Object.entries(p.people || {})) { add(n, n); also.forEach(x => add(x, n)); }
  for (const p of projects) for (const r of p.releases) {
    const n = known[r.author.toLowerCase()] || known[r.author_email.toLowerCase()] || r.author;
    add(r.author_email, n); add(r.author, n);
    const login = /^(?:\d+\+)?([\w-]+)@users\.noreply\.github\.com$/i.exec(r.author_email);
    if (login) add(login[1], n);
  }
}
function roles(p) {
  const out = new Map();
  const add = (x, what, n) => {
    if (!x) return;
    x = who_is(x);
    if (!out.has(x)) out.set(x, {owns: [], wrote: 0, reviewed: 0, ran: 0, signs: false, github: "", hours: false});
    const o = out.get(x);
    if (typeof o[what] === "number") o[what]++; else if (what === "owns") o.owns.push(n); else o[what] = n;
  };
  for (const [s, x] of Object.entries(p.tooling)) x.owners.forEach(o => add(o, "owns", s));
  for (const n of Object.keys(p.roles_by)) add(n, "title", p.roles_by[n]);
  for (const r of p.releases) {
    add(r.author, "wrote");
    r.reviewed_by.split(", ").forEach(e => { if (/@/.test(e)) add(e, "reviewed"); });
    new Set(Object.values(r.stages).map(x => x.ran_by)).forEach(e => add(e, "ran"));
  }
  (p.signers || []).forEach(n => add(n, "signs", true));
  Object.keys((p.calendar || {}).hours || {}).forEach(n => add(n, "hours", true));
  for (const [login, role] of Object.entries((p.access || {}).roles || {})) add(login, "github", role);
  return out;
}
const person = x => { const n = who_is(x), a = el("a", "", n); a.href = "#/person/" + encodeURIComponent(n); return a; };
// What the runs show, not what the settings file claims.
function badge(p) {
  const b = el("span", "pill" + (p.earned ? " tier" : ""), p.earned ? `Tier ${p.earned}: ${TIERS[p.earned]}` : "No tier yet");
  b.title = p.earned ? `The latest finished run did everything tier ${p.earned} needs` : "A project earns its tier from its first finished run";
  return b;
}
const page = () => { try { return decodeURIComponent(location.hash.slice(2)); } catch { return ""; } };

const GITHUB = {admin: "Everything, including settings and access", maintain: "Change code and most settings", write: "Change code", triage: "Manage issues only", read: "Look, but not change"};
// Times are counted in half hours since 1970, so people in different time zones line up.
const HALF = 1800e3, desks = new Map();
let dragging = false;
const clock = n => new Date(n * HALF).toLocaleTimeString(undefined, {hour: "2-digit", minute: "2-digit"});
const day = n => new Date(n * HALF).toLocaleDateString(undefined, {weekday: "short", day: "numeric", month: "short"});
const spans = xs => xs.map(([a, b]) => `${day(a)}, ${clock(a)} to ${clock(b)}`).join("; ");
const ahead = b => b.slots[b.slots.length - 1][1] * HALF > Date.now();
function booked(p, match) {
  const all = ((p.calendar || {}).bookings || []).filter(b => ahead(b) && match(b));
  return all.length ? el("span", "", ...all.map(b => el("span", "line", `${b.title}: ${spans(b.slots)}, ${b.with.map(who_is).join(", ")}`))) : "";
}
function upcoming(n) {
  const all = latest.projects.flatMap(p => ((p.calendar || {}).bookings || []).filter(b => ahead(b) && b.with.some(w => who_is(w) === n)).map(b => ({p, b}))).sort((a, b) => a.b.slots[0][0] - b.b.slots[0][0]);
  return all.length ? [el("h3", "", "Coming up"), el("ul", "person", ...all.map(({p, b}) => bookingRow(p, b, true)))] : [];
}
function invite(p, b) {
  const safe = t => t.replace(/[\\;,]/g, "\\$&").replace(/\r?\n/g, "\\n"), at = n => new Date(n * HALF).toISOString().replace(/[-:]|\.\d+/g, "");
  const lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//stage8//dashboard//EN", ...b.slots.flatMap(([x, y], i) => ["BEGIN:VEVENT", `UID:${b.id}-${i}@stage8`, `DTSTAMP:${at(Math.floor(Date.now() / HALF))}`,
    `DTSTART:${at(x)}`, `DTEND:${at(y)}`, `SUMMARY:${safe(b.title)}`, `DESCRIPTION:${safe(`${p.name}. With ${b.with.map(who_is).join(", ")}`)}`, "END:VEVENT"]), "END:VCALENDAR", ""];
  const a = el("a"); a.href = URL.createObjectURL(new Blob([lines.join("\r\n")], {type: "text/calendar"}));
  a.download = (b.title.replace(/[^\p{L}\p{N} _-]/gu, "").trim() || "booking") + ".ics"; a.click(); setTimeout(() => URL.revokeObjectURL(a.href), 1000);
}
function bookingRow(p, b, named) {
  const run = p.releases.find(r => r.sha === b.run), seat = p.seat || {};
  const press = (text, f) => { const n = el("button", "", text); n.type = "button"; n.onclick = f; n.setAttribute("aria-label", `${text}: ${b.title}`); return n; };
  const about = b.run ? `the run "${run ? run.change : b.run.slice(0, 7)}"${b.stage ? `, ${b.stage} checkpoint` : ""}` : "the whole project";
  return el("li", "", el("span", "pill" + (b.kind === "work" ? " good" : " back"), b.kind === "work" ? "Work" : "Meeting"),
    el("span", "main", el("b", "", b.title), el("span", "line", spans(b.slots)), el("span", "line soft", `${named ? p.name + ": " : ""}For ${about}. ${b.with.map(who_is).join(", ")}. Booked by ${who_is(b.by)}`)),
    el("span", "turn", press("Add to calendar", () => invite(p, b)),
      seat.lead || who_is(b.by) === who_is(seat.name) ? press("Cancel", () => { if (confirm(`Cancel "${b.title}"?`)) save(p, {type: "cancel", booking: b.id}); }) : ""));
}
async function save(p, ask, done) {
  const desk = desks.get(p.i) || {};
  try {
    const a = await fetch("/calendar", {method: "POST", headers: {"Content-Type": "application/json", "X-Stage8": first.token}, body: JSON.stringify({...ask, project: p.i})});
    desk.error = a.ok ? "" : a.status === 403 ? "This page is from an earlier dashboard. Reload it, then try again." : (await a.json()).error;
    if (a.ok) { if (done) done(); draw(await (await fetch("/data.json")).json()); return; }
  } catch { desk.error = "Not saved: the dashboard has stopped. Run stage8 dashboard again."; }
  render();
}

function availability(p, data) {
  if (!desks.has(p.i)) desks.set(p.i, {week: 0, sel: null, only: new Set(), skip: new Set(), add: new Set(), title: "", kind: "meeting", run: "", stage: "", error: "", all: false});
  const desk = desks.get(p.i), cal = p.calendar, seat = p.seat || {}, me = who_is(seat.name), now = Date.now() / HALF;
  const today = new Date(), monday = [today.getFullYear(), today.getMonth(), today.getDate() - (today.getDay() + 6) % 7];
  const at = (d, half, week = desk.week) => Math.floor(new Date(monday[0], monday[1], monday[2] + week * 7 + d, 0, half * 30).getTime() / HALF);
  // Who is free, and who is taken: a booking in any project on this page counts.
  const free = new Map(), taken = new Map();
  for (const [n, xs] of Object.entries(cal.hours)) { const w = who_is(n), set = free.get(w) || new Set(); for (const [a, b] of xs) for (let i = a; i < b; i++) set.add(i); free.set(w, set); }
  for (const q of data.projects) for (const b of (q.calendar || {}).bookings || []) for (const w of new Set(b.with.map(who_is))) {
    const map = taken.get(w) || new Map(); for (const [x, y] of b.slots) for (let i = x; i < y; i++) map.set(i, b); taken.set(w, map); }
  const shared = [...free.keys()].sort(), team = [...new Set([...shared, ...[...p.roles].filter(([, x]) => x.title || x.owns.length || x.wrote || x.ran || x.reviewed).map(([n]) => n), ...p.leads.map(who_is), me])].filter(Boolean).sort((a, b) => a.localeCompare(b));
  for (const n of desk.only) if (!free.has(n)) desk.only.delete(n);
  const counted = desk.only.size ? shared.filter(n => desk.only.has(n)) : shared;
  const open = (n, i) => (free.get(n) || new Set()).has(i) && !(taken.get(n) || new Map()).has(i);
  const bookings = cal.bookings.filter(ahead), marks = new Map();
  for (const b of cal.bookings) for (const [x, y] of b.slots) for (let i = x; i < y; i++) marks.set(i, [...(marks.get(i) || []), b]);
  // Working hours, stretched to fit anyone in another time zone.
  let from = 8, to = 18;
  for (let d = 0; d < 7; d++) for (let h = 0; h < 24; h++) { const a = at(d, h * 2); if (desk.all || marks.has(a) || marks.has(a + 1) || shared.some(n => free.get(n).has(a) || free.get(n).has(a + 1))) { from = Math.min(from, h); to = Math.max(to, h + 1); } }

  const press = (text, id, f, cls, off) => { const b = el("button", cls || "", text); b.type = "button"; b.id = id + p.i; b.disabled = !!off; b.onclick = f; return b; };
  const week = n => { desk.week = n; desk.sel = null; render(); };
  const bar = el("div", "calbar", el("h3", "", `${day(at(0, 0))} to ${day(at(6, 0))}`),
    el("span", "turn", press("Previous week", "wp", () => week(desk.week - 1), "", desk.week < 1), press("This week", "wt", () => week(0), "", !desk.week), press("Next week", "wn", () => week(desk.week + 1), "", desk.week > 7)));
  const chips = el("div", "chips", el("span", "soft", shared.length ? "Count:" : ""), ...shared.map(n => {
    const b = press("", "k" + encodeURIComponent(n), () => { desk.only.has(n) ? desk.only.delete(n) : desk.only.add(n); render(); });
    b.append(face(n, "s"), n, title(p, n) ? el("span", "soft", title(p, n)) : ""); b.setAttribute("aria-pressed", desk.only.has(n)); b.title = `Count only the people you pick`; return b; }));
  const missing = team.filter(n => !free.has(n));

  const grid = el("div", "cal"), cells = [];
  grid.setAttribute("role", "group"); grid.setAttribute("aria-label", "Who is free. Use the arrow keys to move, and Shift with them to pick a longer time");
  grid.append(el("span"), ...[0, 1, 2, 3, 4, 5, 6].map(d => { const n = el("span", "day" + (now >= at(d, 0) && now < at(d + 1, 0) ? " today" : ""), day(at(d, 0)).replace(/[.,]/g, "")); return n; }));
  const paint = () => cells.forEach(({n, d, h}) => { const s = desk.sel, on = !!s && d >= s.d0 && d <= s.d1 && h * 2 < s.k1 && h * 2 + 2 > s.k0; n.classList.toggle("picked", on); n.setAttribute("aria-pressed", on); });
  for (let h = from; h < to; h++) {
    grid.append(el("span", "hour", clock(at(0, h * 2))));
    for (let d = 0; d < 7; d++) {
      const a = at(d, h * 2), who = counted.filter(n => open(n, a) && open(n, a + 1)), here = [...new Set([...(marks.get(a) || []), ...(marks.get(a + 1) || [])])];
      const full = who.length && who.length === counted.length, starts = here.filter(b => h === from || b.slots.some(([x]) => x === a || x === a + 1));
      const n = el("button", "cell" + (full ? " full" : "") + (here.length ? " has" : "") + (a + 2 <= now ? " past" : ""), starts.length ? el("span", "", starts.map(b => b.title).join(", ")) : who.length ? String(who.length) : "");
      n.type = "button"; n.id = `c${p.i}-${d}-${h}`; n.tabIndex = -1; n.dataset.d = d; n.dataset.h = h;
      if (who.length && !here.length) n.style.setProperty("--heat", full ? "100%" : Math.round(12 + 48 * who.length / counted.length) + "%");
      if (me && (free.get(me) || new Set()).has(a) && free.get(me).has(a + 1)) n.classList.add("mine");
      n.title = [`${day(a)}, ${clock(a)} to ${clock(a + 2)}`, here.length ? "Booked: " + here.map(b => `${b.title} (${b.with.map(who_is).join(", ")})`).join("; ") : "", who.length ? `Free: ${who.join(", ")}` : counted.length ? "Nobody is free" : ""].filter(Boolean).join(". ");
      n.setAttribute("aria-label", n.title);
      cells.push({n, d, h}); grid.append(n);
    }
  }
  const pick = (a, b) => { desk.sel = {d0: Math.min(a.d, b.d), d1: Math.max(a.d, b.d), k0: Math.min(a.h, b.h) * 2, k1: Math.max(a.h, b.h) * 2 + 2, a, b}; desk.error = ""; desk.skip.clear(); desk.add.clear(); paint(); };
  const cellOf = e => { const n = e && e.closest && e.closest(".cell"); return n && grid.contains(n) ? {d: +n.dataset.d, h: +n.dataset.h} : null; };
  let start = null;
  grid.onpointerdown = e => { const c = cellOf(e.target); if (!c || e.button) return; start = c; if (e.pointerType !== "mouse") return; e.preventDefault(); dragging = true; pick(c, c); grid.setPointerCapture(e.pointerId); };
  grid.onpointermove = e => { if (!dragging) return; const c = cellOf(document.elementFromPoint(e.clientX, e.clientY)); if (c) pick(start, c); };
  grid.onpointerup = grid.onpointercancel = () => { if (!dragging) return; dragging = false; const b = desk.sel && desk.sel.b; render(); if (b && $(`c${p.i}-${b.d}-${b.h}`)) $(`c${p.i}-${b.d}-${b.h}`).focus({preventScroll: true}); };
  grid.onclick = e => { const c = cellOf(e.target); if (c && (e.detail === 0 || e.pointerType !== "mouse")) { pick(c, c); render(); } };
  grid.onkeydown = e => {
    const c = cellOf(e.target), move = {ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1]}[e.key];
    if (!c || !move) return;
    e.preventDefault();
    const n = {d: Math.max(0, Math.min(6, c.d + move[0])), h: Math.max(from, Math.min(to - 1, c.h + move[1]))};
    if (e.shiftKey) { pick(desk.sel && desk.sel.b.d === c.d && desk.sel.b.h === c.h ? desk.sel.a : c, n); render(); }
    $(`c${p.i}-${n.d}-${n.h}`).focus();
  };
  const s0 = desk.sel, first0 = cells.find(({d, h}) => s0 ? d === s0.b.d && h === s0.b.h : at(d, h * 2 + 2) > now) || cells[0];
  first0.n.tabIndex = 0;
  paint();

  const panel = el("div", "desk"), field = (text, x) => el("label", "", el("span", "soft", text), x);
  const choose = (id, list, now, f) => { const x = el("select"); x.id = id + p.i; for (const [v, t] of list) { const o = el("option", "", t); o.value = v; x.append(o); } x.value = now; x.onchange = () => { f(x.value); render(); }; return x; };
  if (desk.error) { const e = el("p", "no", desk.error); e.setAttribute("role", "alert"); panel.append(e); }
  if (!s0) panel.append(el("h3", "", "Pick a time"), el("p", "soft", "Drag across the hours you want, over as many days as you like. Then say you're free" + (seat.lead ? ", or book people in." : ".")));
  else {
    const slots = []; for (let d = s0.d0; d <= s0.d1; d++) slots.push([at(d, s0.k0), at(d, s0.k1)]);
    const each = []; for (const [a, b] of slots) for (let i = a; i < b; i++) each.push(i);
    const halves = (lo, hi) => { const out = []; for (let k = lo; k <= hi; k++) out.push([k, k === 48 ? "24:00" : clock(at(s0.d0, k))]); return out; };
    panel.append(el("h3", "", s0.d0 === s0.d1 ? day(slots[0][0]) : `${day(slots[0][0])} to ${day(slots[slots.length - 1][0])}`),
      el("div", "pair", field("From", choose("hf", halves(0, 47), s0.k0, v => { s0.k0 = +v; s0.k1 = Math.max(s0.k1, s0.k0 + 1); })), field("To", choose("ht", halves(s0.k0 + 1, 48), s0.k1, v => { s0.k1 = +v; }))));
    const past = slots[slots.length - 1][1] <= now;
    if (me) panel.append(el("div", "pair", press("Lock in: I'm free", "yes", () => save(p, {type: "hours", free: true, slots}), "go", past), press("I'm not free", "nope", () => save(p, {type: "hours", free: false, slots}), "", past)));
    const state = n => { const t = each.map(i => (taken.get(n) || new Map()).get(i)).find(Boolean), k = each.filter(i => open(n, i)).length; return t ? [`Booked: ${t.title}`, "bad"] : k === each.length ? ["Free", "ok"] : k ? ["Free for part of it", "back"] : [free.has(n) ? "Not free" : "Hasn't shared hours", ""]; };
    if (!seat.lead) panel.append(el("ul", "who-free", ...team.map(n => { const [t, c] = state(n); return el("li", "", face(n, "s"), el("span", "", n), el("span", "is " + c, t)); })),
      el("p", "soft", p.leads.length ? `${p.leads.map(who_is).join(" and ")} can book this time.` : "Nobody can book time yet. Choose a lead by running stage8 lead \"Their name\" in this project."));
    else {
      const on = n => desk.add.has(n) || !desk.skip.has(n) && state(n)[0] === "Free" && (!desk.only.size || desk.only.has(n));
      const name = el("input"); name.type = "text"; name.id = "bn" + p.i; name.maxLength = 120; name.value = desk.title; name.placeholder = desk.kind === "work" ? "Fix the failing test" : "Release review"; name.oninput = () => { desk.title = name.value; };
      const form = el("form", "", el("h3", "", "Book people in"),
        el("div", "pair", field("Type", choose("bk", [["meeting", "Meeting"], ["work", "Work"]], desk.kind, v => { desk.kind = v; })), field("Name", name)),
        field("For", choose("br", [["", "The whole project"], ...p.releases.map(r => [r.sha, r.change])], desk.run, v => { desk.run = v; if (!v) desk.stage = ""; })));
      if (desk.run) form.append(field("Checkpoint", choose("bs", [["", "Any"], ...data.stages.map(x => [x, x])], desk.stage, v => { desk.stage = v; })));
      form.append(el("ul", "who-free", ...team.map(n => { const [t, c] = state(n), x = el("input"); x.type = "checkbox"; x.id = "w" + encodeURIComponent(n) + p.i; x.checked = on(n); x.onchange = () => { (x.checked ? desk.add : desk.skip).add(n); (x.checked ? desk.skip : desk.add).delete(n); };
        return el("li", "", el("label", "", x, face(n, "s"), el("span", "", n), el("span", "is " + c, t))); })));
      const go = press(desk.kind === "work" ? "Lock in this work" : "Lock in this meeting", "lock", null, "go", past); go.type = "submit"; go.onclick = null;
      form.append(go);
      form.onsubmit = e => { e.preventDefault(); save(p, {type: "booking", kind: desk.kind, title: desk.title.trim(), with: team.filter(on), run: desk.run, stage: desk.stage, slots}, () => { desk.title = desk.run = desk.stage = ""; desk.sel = null; }); };
      panel.append(form);
    }
  }
  const mine = free.get(me) || new Set(), repeat = () => {
    const slots = [];
    for (let w = 1; w <= 4; w++) for (let d = 0; d < 7; d++) for (let k = 0, a = -1; k <= 48; k++) { const yes = k < 48 && mine.has(at(d, k)); if (yes && a < 0) a = k; if (!yes && a >= 0) { slots.push([at(d, a, desk.week + w), at(d, k, desk.week + w)]); a = -1; } }
    save(p, {type: "hours", free: true, slots}); };
  let has = false; for (let i = at(0, 0); i < at(7, 0); i++) if (mine.has(i)) { has = true; break; }
  const key = el("p", "calkey soft", el("i", "k1"), "Fewer free", el("i", "k2"), "Everyone free", el("i", "k3"), "Booked", el("i", "k4"), "Your hours");
  const under = el("div", "calbar", key, el("span", "turn", has ? press("Repeat my week for 4 weeks", "rep", repeat, "", desk.week > 7) : "", press(desk.all ? "Show working hours" : "Show all 24 hours", "all", () => { desk.all = !desk.all; render(); })));
  const zone = Intl.DateTimeFormat().resolvedOptions().timeZone;
  return el("div", "hours", bar, chips, el("div", "calsplit", el("div", "", grid, under), panel),
    missing.length ? el("p", "note", `Not shared yet: ${missing.join(", ")}.`) : "",
    el("h3", "", "Locked in"), bookings.length ? el("ul", "person", ...bookings.map(b => bookingRow(p, b))) : el("p", "note", "Nothing is booked yet."),
    el("p", "note", `Times are in your time zone, ${zone}. ${p.remote ? "Everyone who can open this repository can see these hours." : "These hours are only on this computer. To share them with the team, run stage8 sync --always in this project."}`));
}

function peoplePage(main, people) {
  const list = el("ul", "person");
  for (const [n, ps] of people) {
    const groups = new Set(ps.map(p => p.group).filter(Boolean)).size;
    list.append(el("li", "", face(n), el("span", "main", person(n), n === latest.you ? ", you" : "", ...[...new Set(ps.map(p => p.roles.get(n).title).filter(Boolean))].map(does)),
      el("span", "aside", plural(ps.length, "project") + (groups ? ` in ${plural(groups, "group")}` : ""))));
  }
  main.append(el("section", "project", el("p", "note", "Everyone who owns, changed, reviewed, ran or can access a project here."), list));
}
function profile(main, n, ps) {
  if (!ps) { main.append(el("p", "empty", `Nobody called ${n} appears in these projects.`)); return; }
  const groups = [...new Set(ps.map(p => p.group).filter(Boolean))], sum = k => ps.reduce((t, p) => t + p.roles.get(n)[k], 0);
  const stages = ps.reduce((t, p) => t + p.roles.get(n).owns.length, 0);
  const ids = Object.keys(known).filter(k => known[k] === n && k !== n.toLowerCase());
  const head = el("div", "head", face(n), el("h2", "", n), ...[...new Set(ps.map(p => p.roles.get(n).title).filter(Boolean))].map(does), n === latest.you ? el("span", "pill good", "You") : "", ids.length ? el("p", "", "Also " + ids.join(", ")) : "",
    el("p", "live", `Part of ${plural(ps.length, "project")}${groups.length ? ` in ${plural(groups.length, "group")}` : ""}. Looks after ${plural(stages, "stage")}, wrote ${plural(sum("wrote"), "commit")}, reviewed ${sum("reviewed")} and ran ${sum("ran")}.`));
  const rows = el("tbody");
  for (const p of ps) {
    const x = p.roles.get(n), a = p.access || {};
    const go = el("a", "", p.name); go.href = "#/"; go.onclick = () => { $("filters").reset(); st = ""; $("q").value = p.name; };
    const git = el("td");
    if (x.github) git.append(link(x.github[0].toUpperCase() + x.github.slice(1), p.repo && `https://github.com/${p.repo}/settings/access`), el("small", "", GITHUB[x.github] || "A custom role"));
    else git.append(!p.repo ? "Not on GitHub" : a.roles ? "None found" : a.problem ? "Not known" : latest.updates ? "Checking" : "Not in snapshots", el("small", "", a.problem || ""));
    const sign = el("td", "", x.signs ? "Yes" : "No", el("small", "", p.tier === 3 || p.earned === 3 ? "Required at tier 3" : "Not required at this tier"));
    rows.append(el("tr", "", el("th", "", go, el("small", "", [p.source && p.source.name, p.earned && `tier ${p.earned}`].filter(Boolean).join(", "))),
      el("td", "", x.owns.length === 8 ? "Every stage" : x.owns.join(", ") || "None"), git, sign));
  }
  const did = [];
  for (const p of ps) for (const r of p.releases) {
    const what = [who_is(r.author) === n && "wrote", r.reviewed_by.split(", ").some(e => who_is(e) === n) && "reviewed",
      Object.values(r.stages).some(x => who_is(x.ran_by) === n) && "ran"].filter(Boolean);
    if (what.length) did.push({p, r, what});
  }
  did.sort((a, b) => new Date(b.r.at) - new Date(a.r.at));
  const list = el("ul", "person");
  for (const {p, r, what} of did.slice(0, 20)) {
    const go = el("a", "", r.change); go.href = "#/"; go.onclick = () => { $("filters").reset(); st = ""; $("q").value = r.sha; points.delete(p.i + r.sha); open.add(p.i + r.sha); };
    list.append(el("li", "", el("span", "main", go), el("span", "aside", `${p.name}: ${what.join(" and ")}. ${r.result}, ${ago(r.at)}`)));
  }
  main.append(el("section", "project", head,
    el("h3", "", "Responsibilities and access"),
    el("div", "wide", el("table", "", el("thead", "", el("tr", "", ...["Project", "Looks after", "GitHub access", "Trusted to sign releases"].map(h => el("th", "", h)))), rows)),
    el("p", "note", "stage8 shows access but doesn't control it. Change it in GitHub, or in the project's .stage8/signers file."),
    ...upcoming(n),
    el("h3", "", "Recent work"), did.length ? list : el("p", "note", "No commits, reviews or runs recorded yet.")));
}
function role(who, x) {
  const parts = [x.title ? "is " + x.title : "", x.owns.length === 8 ? "owns every stage" : x.owns.length ? "owns " + x.owns.join(", ") : "",
    x.github ? `${x.github} on GitHub` : "", x.signs ? "can sign releases" : "", x.wrote ? "wrote " + plural(x.wrote, "commit") : "", x.reviewed ? "reviewed " + x.reviewed : "", x.ran ? "ran " + x.ran : ""];
  return `${who} ${parts.filter(Boolean).join("; ")}`;
}
function options(select, any, list) {
  const now = select.value, sig = JSON.stringify([any, list]);
  if (select.dataset.sig === sig) return;
  select.dataset.sig = sig;
  select.replaceChildren(...[["", any], ...list].map(([v, t]) => { const o = el("option", "", t); o.value = v; return o; }));
  select.value = list.some(([v]) => v === now) ? now : "";
}

function draw(data) {
  latest = data;
  latest.updates = first.updates;
  learn(data.projects);
  data.projects.forEach((p, i) => { p.i = i; p.brief ||= ""; p.roles_by = p.roles_by || p.roles || {}; p.roles = roles(p); });
  data.you = data.me.map(who_is).find(n => data.projects.some(p => p.roles.has(n))) || "";
  const groups = new Map(), people = new Map();
  for (const p of data.projects) {
    groups.set(p.group, (groups.get(p.group) || 0) + 1);
    for (const who of p.roles.keys()) people.set(who, (people.get(who) || 0) + 1);
  }
  const named = [...groups].filter(([g]) => g).sort((a, b) => a[0].localeCompare(b[0]));
  $("g").hidden = !named.length;
  $("folder").replaceChildren(...(data.folder ? ["Showing ", el("b", "", data.folder)] : []));
  options($("g"), "Every group", [...named.map(([g, n]) => ["g:" + g, `${g} (${n})`]), ...(groups.has("") && named.length ? [["none", `Not in a folder (${groups.get("")})`]] : [])]);
  const tiers = [1, 2, 3, 0].filter(t => data.projects.some(p => (p.earned || 0) === t));
  $("tier").hidden = tiers.length < 2;
  options($("tier"), "Any tier", tiers.map(t => ["t" + t, t ? `Tier ${t}: ${TIERS[t]}` : "No tier yet"]));
  options($("who"), "Anyone", [...people].sort((a, b) => (b[0] === data.you) - (a[0] === data.you) || a[0].localeCompare(b[0]))
    .map(([w, n]) => ["p:" + w, `${w}${w === data.you ? ", you" : ""} (${n})`]));
  render();
}

function render() {
  if (dragging) return;  // redrawing would drop the drag; letting go draws anyway
  const data = latest, main = $("main"), was = document.activeElement, focus = was && was.id, caret = was && was.type === "text" ? was.selectionStart : null;
  const q = $("q").value.trim().toLowerCase(), g = $("g").value, who = $("who").value.slice(2), tier = $("tier").value;
  const state = p => { const n = p.releases[0]; return {live: p.releases.some(r => r.sha === p.live), on: p.online.ok === true, off: p.online.ok === false, bad: !!p.error || !!n && ["bad", "back"].includes(n.tone), idle: !!n && n.tone === "idle"}; };
  const at = page(), one = at.startsWith("person/");
  $("filters").hidden = $("key").hidden = one || at === "people";
  for (const [id, on] of [["nav-projects", !$("filters").hidden], ["nav-people", $("filters").hidden]])
    on ? $(id).setAttribute("aria-current", "page") : $(id).removeAttribute("aria-current");
  $("title").textContent = one ? "Profile" : at === "people" ? "People" : "Projects";
  jump(data, state);
  if ($("filters").hidden) {
    const people = new Map();
    for (const p of data.projects) for (const n of p.roles.keys()) people.set(n, [...(people.get(n) || []), p]);
    const list = [...people].sort((a, b) => (b[0] === data.you) - (a[0] === data.you) || a[0].localeCompare(b[0]));
    main.replaceChildren();
    one ? profile(main, at.slice(7), people.get(at.slice(7))) : peoplePage(main, list);
    $("sum").textContent = plural(people.size, "person").replace("persons", "people");
    return;
  }
  const has = (...t) => t.join("\n").toLowerCase().includes(q), shown = [], counts = {"": 0, on: 0, off: 0, bad: 0, idle: 0};
  for (const p of data.projects) {
    const live = p.releases.find(r => r.sha === p.live);
    const now = state(p), failed = now.bad;
    if (g && g !== (p.group ? "g:" + p.group : "none")) continue;
    if (who && !p.roles.has(who)) continue;
    if (tier && tier !== "t" + (p.earned || 0)) continue;
    let rows = p.releases;
    if (q && !has(p.name, p.group, p.brief, (p.source || {}).name || "", ...Object.values(p.tooling).flatMap(x => x.steps.flatMap(t => t.tools))))
      rows = rows.filter(r => has(r.change, r.ticket, r.intent, r.version, r.sha));
    if (q && !rows.length && !has(p.name, p.group, p.brief, (p.source || {}).name || "")) continue;
    for (const k in counts) if (k === "" || now[k]) counts[k]++;
    if (st && !now[st]) continue;
    shown.push({p, rows, live, failed});
  }
  shown.sort((a, b) => !a.p.group - !b.p.group || a.p.group.localeCompare(b.p.group) || a.p.i - b.p.i);
  main.replaceChildren();
  let last = null;
  for (const {p, rows, live} of shown) {
    if (p.group !== last && data.projects.some(x => x.group)) {
      const all = shown.filter(x => x.p.group === p.group).map(x => state(x.p)), up = all.filter(x => x.on).length, down = all.filter(x => x.off).length;
      main.append(el("h2", "group", folder(), p.group || "Not in a folder", el("span", "", plural(all.length, "project")),
        up ? el("span", "pill on", `${up} online`) : "", down ? el("span", "pill offline", `${down} offline`) : ""));
    }
    last = p.group;
    const head = el("div", "head", el("h2", "", p.name), p.error ? "" : badge(p),
      p.online.ok === true ? el("span", "pill on", "Online") : p.online.ok === false ? el("span", "pill offline", "Offline") : "");
    if (p.source) head.append(el("p", "repo", p.source.name ? link(p.source.name, p.source.url) : "Not in an online repository yet"));
    if (!p.error) head.append(live
      ? el("p", "live", el("span", "pill live", "Live"), el("b", "", [live.version, live.change].filter(Boolean).join(", ")), time(live.deployed_at))
      : el("p", "", "Nothing is live yet"));
    if (p.site && !p.error) head.append(el("p", "live" + (p.online.ok === false ? " down" : ""), link(p.site.replace(/^https?:\/\//, "").replace(/\/$/, ""), p.site),
      p.online.at ? el("span", "", p.online.ok ? `answered in ${p.online.ms} ms, checked ` : `offline: ${p.online.note}, since `, time(p.online.ok ? p.online.at : p.online.since)) : data.updates ? "checking" : ""));
    if (data.updates && !p.error) {
      const y = p.sync || {};
      head.append(el("p", "meta" + (y.problem || y.unsent ? " warn" : ""), p.where ? p.where + ". " : "", !p.remote ? "Records are only on this computer"
        : y.problem ? `Can't reach the team's records: ${y.problem}.${y.at ? ` Last checked ${ago(y.at)}` : ""}`
        : y.unsent ? "Some records here haven't been shared yet. Run stage8 sync in this project"
        : y.at ? "In step with the team" : "Checking the team's records"));
    }
    if (who) { const a = el("a", "", "See profile"); a.href = "#/person/" + encodeURIComponent(who); head.append(el("p", "role", role(who, p.roles.get(who)), " ", a)); }
    const box = el("section", "project", head);
    box.id = "p" + p.i;
    main.append(box);
    if (p.error) { box.append(el("p", "note", p.error)); continue; }
    const n = progress(p), view = q || !views.has(p.i) ? "releases" : views.get(p.i), bar = el("div", "views"), body = el("div");
    bar.setAttribute("role", "tablist"); body.setAttribute("role", "tabpanel"); body.id = "v" + p.i;
    for (const [v, t] of [["releases", "Runs"], ["brief", "Brief" + (n.all ? ` ${n.done}/${n.all}` : "")], ["team", "Team and tools"], ...(p.calendar ? [["hours", "Availability"]] : [])]) {
      const b = el("button", "", t);
      b.type = "button"; b.id = v + p.i; b.setAttribute("role", "tab"); b.setAttribute("aria-selected", v === view); b.setAttribute("aria-controls", body.id);
      b.onclick = () => { views.set(p.i, v); if ($("q").value && v !== "releases") $("q").value = ""; render(); };
      bar.append(b);
    }
    box.append(bar, body);
    if (view === "brief") { body.append(brief(p)); continue; }
    if (view === "hours" && p.calendar) { body.append(availability(p, data)); continue; }
    if (view === "team") { body.append(climb(p), Object.keys(p.tooling).length ? team(p, data.stages) : el("p", "note", "The settings file needs fixing before this can be shown.")); continue; }
    body.append(el("div", "grid names", el("span", "", rows.length < p.releases.length ? `${rows.length} of ${plural(p.releases.length, "commit")} match` : "Commits, newest first"),
      el("span", "stations", ...data.stages.map(s => {
        const all = ((p.tooling[s] || {}).owners || []).map(who_is), o = all.join(" and "), n = el("span", "", all.length ? el("span", "faces", ...all.slice(0, 3).map(x => face(x, "s"))) : "", s);
        const full = all.map(x => title(p, x) ? `${x} (${title(p, x)})` : x).join(" and ");
        n.title = o ? `${full} look${all.length === 1 ? "s" : ""} after ${s}` : `Nobody looks after ${s} yet`;
        return n;
      }))));
    rows.forEach(r => {
      const key = p.i + r.sha, id = "r" + key;
      const head = el("button", "what", face(who_is(r.author)), el("span", "", el("b", "", r.change),
        el("span", "sub", el("span", "pill " + r.tone, r.result), el("span", "", who_is(r.author), does(title(p, who_is(r.author)))), r.tier ? el("span", "", `Tier ${r.tier}`) : "", r.ticket && !r.stages.plan ? el("span", "", `Ticket ${r.ticket}`) : "", time(r.at)))), row = el("div", "row grid", head, track(r, data.stages, id));
      const inner = el("div"), more = el("div", "fold", inner);
      head.id = id; head.type = "button"; more.id = id + "d";
      head.setAttribute("aria-controls", more.id);
      // Click the run for all eight checkpoints, or one dot for just that one.
      const show = () => {
        const s = points.get(key), on = !!s || open.has(key);
        if (on) inner.replaceChildren(s ? checkpoint(r, s, data.stages, p, go) : details(r, data.stages, p));
        more.classList.toggle("on", on); more.inert = !on;
        head.setAttribute("aria-expanded", !s && on);
        for (const d of row.querySelectorAll("button.stop")) { d.classList.toggle("chosen", d.dataset.stage === s); d.setAttribute("aria-expanded", d.dataset.stage === s); }
      };
      const go = s => {
        open.delete(key);
        if (s) points.set(key, s); else { points.delete(key); open.add(key); }
        show();
        (s ? $(`${id}-${s}`) : head).focus({preventScroll: true});
      };
      show();
      row.onclick = e => {
        if (e.target.closest("a")) return;
        const dot = e.target.closest("button.stop"), s = dot && dot.dataset.stage;
        if (s && points.get(key) !== s) { go(s); return; }
        const was = open.has(key);
        points.delete(key); open.delete(key);
        if (!s && !was) open.add(key);
        show();
      };
      body.append(el("div", "release", row, more));
    });
    if (p.hidden) body.append(el("p", "note", `${p.hidden} older commits not shown, and not searched.`));
  }
  if (!shown.length) main.append(el("p", "empty", `Nothing here matches. This dashboard shows ${data.projects.map(p => p.name).join(", ")}. To see other projects, clear the filters or open it from the folder that holds them.`));
  const total = data.projects.length, on = q || g || who || st || tier;
  const gs = new Set(shown.map(x => x.p.group).filter(Boolean)).size, bad = shown.filter(x => x.failed).length;
  $("clear").hidden = !on;
  $("tabs").replaceChildren(...[["", "All"], ["on", "Online"], ["off", "Offline"], ["bad", "Needs attention"], ["idle", "Not run"]].map(([v, t]) => {
    const b = el("button", "", t, el("small", "", String(counts[v])));
    b.type = "button"; b.id = "tab-" + v; b.setAttribute("aria-pressed", st === v);
    b.onclick = () => { st = v; render(); };
    return b;
  }));
  $("sum").textContent = [on ? `Showing ${shown.length} of ${plural(total, "project")}` : plural(total, "project"),
    gs ? `in ${plural(gs, "group")}` : ""].filter(Boolean).join(" ") + (shown.length ? bad ? `, ${bad} where the newest commit failed` : ", no failures in the newest commits" : "");
  if (focus && $(focus)) { $(focus).focus({preventScroll: true}); if (caret !== null) $(focus).setSelectionRange(caret, caret); }
}
let st = "";
const shut = new Set();
function folder() {
  const n = document.createElementNS("http://www.w3.org/2000/svg", "svg"), d = document.createElementNS(n.namespaceURI, "path");
  n.setAttribute("viewBox", "0 0 20 20"); n.setAttribute("class", "folder"); n.setAttribute("aria-hidden", "true");
  d.setAttribute("d", "M2 5.5A1.5 1.5 0 0 1 3.5 4h4l2 2h7A1.5 1.5 0 0 1 18 7.5v7a1.5 1.5 0 0 1-1.5 1.5h-13A1.5 1.5 0 0 1 2 14.5z");
  n.append(d);
  return n;
}
const views = new Map(), points = new Map();
function jump(data, state) {
  const box = $("jump"), sorted = [...data.projects].sort((a, b) => !a.group - !b.group || a.group.localeCompare(b.group) || a.i - b.i);
  const kids = [];
  const grouped = data.projects.some(p => p.group);
  let last = null;
  for (const p of sorted) {
    if (grouped && p.group !== last) {
      const f = el("button", "fold-er", folder(), el("span", "", p.group || "Not in a folder"), el("small", "", String(sorted.filter(x => x.group === p.group).length)));
      f.type = "button"; f.setAttribute("aria-expanded", !shut.has(p.group)); f.id = "f" + p.i;
      f.onclick = () => { shut.has(p.group) ? shut.delete(p.group) : shut.add(p.group); jump(latest, state); $(f.id).focus(); };
      kids.push(f);
    }
    last = p.group;
    if (grouped && shut.has(p.group)) continue;
    const s = state(p), newest = p.releases[0], b = el("button", "", el("span", "dot " + (p.error || s.off ? "bad" : s.on ? "live" : s.bad ? newest.tone : s.live ? "good" : newest && newest.tone === "good" ? "good" : "")), el("span", "", p.name));
    b.type = "button"; b.title = s.off ? "Offline" : s.on ? "Online" : s.bad ? "Needs attention" : s.live ? "Live" : "Nothing live";
    b.onclick = () => {
      if (page()) { location.hash = "#/"; }
      if (!$("p" + p.i)) { $("filters").reset(); st = ""; }
      setTimeout(() => { render(); $("p" + p.i).scrollIntoView({behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth"}); }, 30);
    };
    if (grouped) b.className = "in";
    kids.push(b);
  }
  const top = box.scrollTop;
  box.replaceChildren(...kids);
  box.scrollTop = top;
}
const theme = $("theme"), dark = () => document.documentElement.dataset.theme === "dark";
const label = () => theme.textContent = dark() ? "Light mode" : "Dark mode";
theme.onclick = () => { document.documentElement.dataset.theme = dark() ? "light" : "dark"; label(); try { localStorage.setItem("stage8-theme", dark() ? "dark" : "light"); } catch {} };
label();
addEventListener("hashchange", () => { render(); scrollTo(0, 0); });
$("filters").oninput = render;
$("filters").onsubmit = e => e.preventDefault();
$("filters").onreset = () => { st = ""; setTimeout(() => { render(); }); };

draw(first);
const sync = $("sync");
if (first.updates) {
  let seen = "";
  sync.textContent = "Updates by itself";
  setInterval(async () => {
    for (const n of document.querySelectorAll("time")) n.textContent = ago(n.dateTime);
    try {
      const text = await (await fetch("/data.json")).text();
      if (text !== seen) { seen = text; draw(JSON.parse(text)); }
      sync.textContent = "Updates by itself";
    } catch { sync.textContent = "Not updating: run stage8 dashboard again"; }
  }, 3000);
} else sync.textContent = "Snapshot";
</script>
</html>
"""


def find_projects(paths):
    """The given folders, or the project we are in, or every project up to two levels down."""
    def is_project(d):
        return (d / CONFIG).is_file() and (d / ".git").exists()
    here = Path(START).resolve()
    if paths:
        found = [(here / Path(p).expanduser()).resolve() for p in paths]
        for d in found:
            if not is_project(d):
                raise Stage8Error(f"{d} is not a stage8 project (no {CONFIG}, or not a git repository)")
        return found
    for d in (here, *here.parents):
        if is_project(d):
            return [d]
    def folders(d):
        try:
            return sorted(x for x in d.iterdir() if x.is_dir() and not x.is_symlink()
                          and x.name[0] != "." and x.name != "node_modules")
        except OSError:
            return []
    found = []
    for d in folders(here):  # a project, or a folder that groups some
        found += [d] if is_project(d) else [x for x in folders(d) if is_project(x)]
    if not found:
        raise Stage8Error("no stage8 projects here: run this from a project, or from the folder "
                          "that holds your projects")
    return found


def group_of(cfg, path):
    """The group a project names, or else the folder it was found in."""
    if cfg.get("group"):
        return str(cfg["group"])
    start = Path(START).resolve()
    alone = path == start or path in start.parents  # opened from inside this one project
    loose = path.parent in (Path.home().resolve(), Path(path.anchor))
    return "" if alone or loose else path.parent.name


def current_run():
    try:
        run = json.loads((state_dir() / "running").read_text())
        os.kill(run["pid"], 0)
        return run
    except (OSError, ValueError, KeyError, TypeError):
        return None  # not running, or a leftover from a run that was killed


def log_tail(sha, stage, step):
    path = state_dir() / sha / f"{STAGES.index(stage) + 1}-{stage}-{step}.log"
    try:
        text = path.read_text(errors="replace")
    except OSError:
        return ""
    return "\n".join(re.sub(r"\x1b\[[0-9;]*m", "", text).rstrip().splitlines()[-25:])


def earned_tier(state, cfg, signed):
    """The highest tier a finished run really met, and what it lacked for the next one.

    This looks at what ran, not at the `tier` setting. A waiver only counts up to the tier the
    project had chosen: skipping a step is allowed there, but it doesn't earn a higher one.
    """
    if first_open(state) < len(STAGES):
        return 0, []
    did = {(s, x["name"]): x["status"] for s, e in state.items() for x in e["steps"]}
    chosen = max(e["tier"] for e in state.values())
    try:
        if "rollback" in steps_of(cfg, "deploy"):
            did["deploy", "rollback"] = "passed"  # it only runs when needed, so having it counts
    except (AttributeError, KeyError, TypeError):
        pass
    best = 0
    for tier in (1, 2, 3):
        lacks = [f"{s}: {n}" for s in STAGES for n in REQUIRED[s][tier]
                 if did.get((s, n)) != "passed" and not (did.get((s, n)) == "waived" and tier <= chosen)]
        if tier == 3 and not lacks and not signed():
            lacks = ["signed records"]
        if lacks:
            return best, lacks
        best = tier
    return best, []


def plan_ticket(state, sha):
    try:
        return str(read_plan(git("show", f"{sha}:{PLAN}", check=False).stdout).get("ticket") or "")
    except StepError:
        return ""


def where_done(stage, x, sha, commits, facts, ticket):
    """What to show under a stage, and where to go to see the real thing."""
    if x["status"] in ("noop", "running") or not x["steps"]:
        return {}
    if all(s["status"] == "waived" for s in x["steps"]):
        return {"text": "Skipped"}
    link = next((s["link"] for s in x["steps"] if s.get("link")), "")
    commit = commits + sha if commits else ""
    if stage == "plan":
        page = re.sub(r"/commit/$", f"/blob/{sha}/{PLAN}", commits) if "/commit/" in commits else commit
        return {"text": ticket or "Plan", "url": link or page}
    if stage == "code":
        return {"text": sha[:7], "url": link or commit}
    run = x["ran_on"].get("url", "")
    if stage == "release":
        version = facts.get("version") or ""
        # Automation pushes its tags. A laptop might not have, so don't promise that page exists.
        tag = re.sub(r"/commit/$", f"/releases/tag/{version}", commits) \
            if version and run and commits.startswith("https://github.com/") else ""
        return {"text": version or "Tagged", "url": link or tag or run or commit}
    tools = list(dict.fromkeys(t for s in x["steps"] for t in s.get("tools", [])))
    tools = [t for t in tools if t != "stage8"] or tools
    # When a stage failed, the tool to name is the one that stopped it.
    stopped = next((t for s in x["steps"] if s["status"] == "failed" for t in s.get("tools", [])), "")
    if stopped:
        return {"text": stopped, "url": link or run, "all": stopped}
    more = f" +{len(tools) - 1}" if len(tools) > 1 else ""
    return {"text": tools[0] + more if tools else "Own script", "url": link or run,
            "all": ", ".join(tools)}


def release_view(sha, row, run, logs, now, commits):
    entries = read_ledger(sha)
    state, back = replay(entries), ""
    if entries and entries[-1]["status"] in ("rolled_back", "rollback_failed"):
        # Show how far the release got, not only where it was put back to.
        back = entries[-1]["status"]
        state = replay(entries[:-1])
    stages, failed = {}, ""
    for name, e in state.items():
        steps = []
        for x in e["steps"]:
            step = {k: x[k] for k in ("name", "status", "ms", "reason", "until", "error") if k in x}
            if logs and x["status"] == "failed":
                step["log"] = log_tail(sha, name, x["name"])
            steps.append(step)
        stages[name] = {"status": e["status"], "steps": steps, "error": e.get("error", "")}
        if e["status"] == "failed":
            failed = name
    if back:
        stages.setdefault("deploy", {"steps": []})["back"] = True
    done = first_open(state)
    if run:
        result, tone = f"Running {run['stage']}", "busy"
        stages[run["stage"]] = {"status": "running", "steps": []}
    elif back:
        result, tone = (("Rolled back", "back") if back == "rolled_back"
                        else ("Rollback failed", "bad"))
    elif failed and row and row["outcome"].startswith("Live"):
        result, tone = row["outcome"], "bad"
    elif failed:
        result, tone = f"Stopped at {failed}", "bad"
    elif row and done == len(STAGES):
        result, tone = row["outcome"], "live" if row["outcome"] == "Live" else "good"
    elif done == len(STAGES):
        result, tone = "Passed, not deployed", "good"
    elif done:
        result, tone = f"Passed {STAGES[done - 1]}", "good"
    else:
        result, tone = "Not run yet", "idle"
    # The commit holds its own configuration, so even old releases can name their tools.
    then = {}
    try:
        then = yaml.load(git("show", f"{sha}:{CONFIG}", check=False).stdout, StrictLoader)
        info = tooling(then, git("show", f"{sha}:package.json", check=False).stdout) \
            if not validate(then)[0] or entries else {}
    except (yaml.YAMLError, AttributeError, TypeError, KeyError):
        info = {}
    facts = {k: v for e in state.values() for k, v in e.get("outputs", {}).items()}
    facts |= {"sha": sha, "short_sha": sha[:12]}
    for name, x in stages.items():
        uses = {t["name"]: t["tools"] for t in info.get(name, {}).get("steps", [])}
        # Links may be added after a release, so today's are used when it had none.
        links = {t["name"]: t["link"] for i in (now, info)
                 for t in i.get(name, {}).get("steps", []) if t["link"]}
        x["owner"] = info.get(name, {}).get("owner", "")
        x["ran_by"] = state[name]["actor"] if name in state else ""
        for step in x["steps"]:
            step["tools"] = uses.get(step["name"], [])
            step["link"] = fill_link(links.get(step["name"], ""), facts)
    problem = check_chain(entries, sha)
    if problem:
        result, tone = "Record not intact", "bad"
    tier, lacks = (0, []) if problem or back else earned_tier(
        state, then, lambda: not check_signatures(entries, SIGNERS)[0])
    if row is None:
        plan = git("show", f"{sha}:{PLAN}", check=False).stdout
        try:
            meta = read_plan(plan)
        except StepError:
            meta = {}
        row = {"intent": meta.get("intent") or "", "ticket": meta.get("ticket") or "",
               "reviewed_by": "", "version": "", "deployed_by": "",
               "record": f"BROKEN: {problem}" if problem else ""}
    ticket_link = next((x["link"] for x in stages.get("plan", {}).get("steps", [])
                        if x["name"] == "ticket"), "")
    pushed = commits and git("branch", "-r", "--contains", sha, check=False).stdout.strip()
    for name, x in stages.items():
        x["ran_on"] = state[name].get("ran_on", {}) if name in state else {}
        x["at"] = state[name]["at"] if name in state else ""
        x["ref"] = where_done(name, x, sha, commits if pushed else "", facts, plan_ticket(state, sha))
    return {"sha": sha, "change": git("log", "-1", "--format=%s", sha),
            "ticket_link": ticket_link, "commit_link": commits + sha if pushed else "",
            "author": git("log", "-1", "--format=%an", sha),
            "author_email": git("log", "-1", "--format=%ae", sha),
            "at": entries[-1]["at"] if entries else git("log", "-1", "--format=%cI", sha),
            "result": result, "tone": tone, "stages": stages, "back": back,
            "tier": tier, "lacks": lacks,
            **{k: str(row.get(k, "")) for k in ("intent", "ticket", "reviewed_by", "version",
                                               "deployed_by", "deployed_at", "record")}}


def project_view(path, logs, limit=25):
    os.chdir(path)
    try:
        cfg, head, run = load_config(), resolve(), current_run()
        rows = {r["commit"]: r for r in collect("0000", "9999", SIGNERS)[0]}
        p = git("notes", f"--ref={NOTES}", "list", check=False)
        noted = [l.split()[1] for l in p.stdout.splitlines()] if not p.returncode else []
        shas = {c for c in noted if git_ok("cat-file", "-e", f"{c}^{{commit}}")} | {head}
        pkg = Path("package.json")
        info = {} if validate(cfg)[0] else tooling(
            cfg, pkg.read_text() if pkg.exists() else "", commands=logs)
        commits = commit_base()
        views = [release_view(c, rows.get(c), run if run and run["sha"] == c else None, logs,
                              info, commits)
                 for c in shas]
        # A commit that hasn't run yet is the newest thing there is, whatever its date says.
        age = ages(shas)
        views.sort(key=lambda v: (v["sha"] == head and not v["stages"],
                                  dt.datetime.fromisoformat(v["at"]), age[v["sha"]]), reverse=True)
        live = next((v["sha"] for v in views if v["sha"] in rows
                     and rows[v["sha"]]["outcome"].startswith("Live")), "")
        latest = next((v for v in views if v["tier"]), {"tier": 0, "lacks": []})
        return {"name": str(cfg.get("project")), "path": str(path), "tier": cfg.get("tier"),
                "earned": latest["tier"], "lacks": latest["lacks"],
                "tooling": info, "group": group_of(cfg, path), "source": repository(),
                "people": {} if validate(cfg)[0] else cfg.get("people") or {},
                "brief": read_brief(), "roles": {} if validate(cfg)[0] else cfg.get("roles") or {},
                "site": "" if validate(cfg)[0] else site_of(cfg, {
                    k: v for e in replay(read_ledger(live)).values()
                    for k, v in e.get("outputs", {}).items()} if live else {}),
                "leads": [] if validate(cfg)[0] else leads_of(cfg),
                # Hours are personal, so a snapshot made to be passed around leaves them out.
                "calendar": read_calendar() if logs else None, "ids": git_ids() if logs else [],
                "signers": trusted_names(), "remote": str(cfg.get("sync") or ""),
                "repo": commits[len("https://github.com/"):-len("/commit/")]
                if commits.startswith("https://github.com/") else "",
                "live": live, "releases": views[:limit], "hidden": max(0, len(views) - limit)}
    except Stage8Error as e:
        return {"name": path.name, "path": str(path), "error": str(e), "releases": [],
                "group": group_of({}, path), "tooling": {}, "live": ""}


def read_brief():
    try:
        return Path(BRIEF).read_text(errors="replace")[:20000]
    except OSError:
        return ""


def site_of(cfg, outputs):
    """The live address: named outright, or taken from the ping step of the live release."""
    if cfg.get("site"):
        return str(cfg["site"])
    for step in steps_of(cfg, "monitor").values():
        if isinstance(step, dict) and step.get("use") == "ping":
            env = {f"S8_OUT_{k.upper()}": v for k, v in outputs.items()}
            url = re.sub(r"\$\{(\w+)\}", lambda m: env.get(m[1], ""), step["url"])
            return url if re.match(r"https?://[^\s/]", url) else ""
    return ""


def is_online(url):
    """Ask a site for its page, the way a visitor would."""
    start = time.monotonic()
    try:
        ask = urllib.request.Request(url, headers={"User-Agent": f"stage8/{__version__}"})
        with urllib.request.urlopen(ask, timeout=10) as r:
            r.read(1)
        ok, note = True, ""
    except urllib.error.HTTPError as e:
        # Asking a visitor to sign in still means the site is up.
        ok, note = e.code in (401, 403), f"it answers with error {e.code}"
        e.close()
    except (urllib.error.URLError, OSError, ValueError):
        ok, note = False, "no answer from this computer"
    return {"ok": ok, "note": "" if ok else note, "ms": round((time.monotonic() - start) * 1000)}


def trusted_names():
    try:
        lines = Path(SIGNERS).read_text().splitlines()
    except OSError:
        return []
    return [l.split()[0] for l in lines if l.strip() and l[0] != "#"]


def github_roles(repo):
    """Who can do what in a GitHub repository, according to GitHub."""
    try:
        p = subprocess.run(["gh", "api", "--paginate", f"repos/{repo}/collaborators",
                            "-q", '.[] | .login + " " + .role_name'],
                           capture_output=True, text=True, timeout=20, stdin=subprocess.DEVNULL)
    except FileNotFoundError:
        return {"problem": "Needs the GitHub command-line tool (gh)"}
    except subprocess.TimeoutExpired:
        return {"problem": "GitHub did not answer"}
    if p.returncode:
        return {"problem": "GitHub did not share this list. You may need `gh auth login`, "
                           "or permission to change the repository"}
    return {"roles": dict(l.split(" ", 1) for l in p.stdout.splitlines() if " " in l),
            "checked": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")}


def short(path):
    """A folder the way people write it, with ~ for home."""
    home = Path.home().resolve()
    return str(Path("~") / path.relative_to(home)) if path.is_relative_to(home) else str(path)


class Board:
    """Reads projects from disk, and re-reads one only when something in it has changed."""

    def __init__(self, projects, logs):
        self.projects, self.logs = projects, logs
        self.cache, self.lock = {}, threading.Lock()
        self.me = git_ids()
        self.access, self.synced, self.sites = {}, {}, {}
        self.loaded = threading.Event()  # set once every project has been read
        self.folder = short(projects[0] if len(projects) == 1 else Path(START).resolve())

    def sync(self, path, remote):
        """Fetch only: opening a dashboard should never send anything."""
        was = self.synced.get(path, {})
        try:
            pull_records(remote, path, wait=1)
            now = {"at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "problem": ""}
        except (Stage8Error, OSError) as e:
            now = {"at": was.get("at", ""), "problem": str(e)}
        self.synced[path] = {**now, "unsent": unsent(path)}

    def check_sites(self):
        """Ask every live site at once, and remember when each one last changed."""
        urls = {v["site"] for _, v in list(self.cache.values()) if v.get("site")}
        with concurrent.futures.ThreadPoolExecutor(8) as pool:
            for url, now in zip(urls, pool.map(is_online, urls)):
                was = self.sites.get(url, {})
                at = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
                self.sites[url] = {**now, "at": at,
                                   "since": was["since"] if was.get("ok") == now["ok"] else at}

    def watch_sites(self, every=60):
        self.loaded.wait()
        while True:
            self.check_sites()
            # A site added while the page is open shouldn't have to wait its turn.
            until = time.monotonic() + every
            while time.monotonic() < until and all(
                    v.get("site") in self.sites for _, v in list(self.cache.values()) if v.get("site")):
                time.sleep(2)

    def watch_records(self, every=30):
        self.loaded.wait()
        while True:
            for path, (_, view) in list(self.cache.items()):
                if view.get("remote"):
                    self.sync(path, view["remote"])
            time.sleep(every)

    def watch_access(self):
        """Ask GitHub now and every five minutes, without holding up the page."""
        self.loaded.wait()
        while True:
            for repo in {v["repo"] for _, v in list(self.cache.values()) if v.get("repo")}:
                self.access[repo] = github_roles(repo)
            time.sleep(300)

    def fingerprint(self, path):
        os.chdir(path)
        run = current_run()
        config = Path(CONFIG)
        return (git("rev-parse", "HEAD", check=False).stdout,
                git("for-each-ref", "--format=%(objectname)",
                    *(refs_of(n)[0] for n in (NOTES, CALENDAR)), check=False).stdout,
                config.stat().st_mtime_ns if config.exists() else 0, read_brief(), git_ids(),
                run and (run["sha"], run["stage"]))

    def write(self, i, ask):
        """Add one thing to a project's calendar, then share it if the project shares its records."""
        path = self.projects[i]
        with self.lock:
            os.chdir(path)
            cfg = valid_config()
            write_calendar(cfg, git_ids(), ask)
        if cfg.get("sync"):
            threading.Thread(target=self.share, args=(path, str(cfg["sync"])), name="share",
                             daemon=True).start()

    def share(self, path, remote):
        was = self.synced.get(path, {})
        try:
            push_records(remote, path, [CALENDAR])
            self.synced[path] = {**was, "problem": "", "unsent": unsent(path)}
        except (Stage8Error, OSError) as e:
            self.synced[path] = {**was, "problem": str(e), "unsent": True}

    def seat(self, view):
        """Who is looking at this project, and whether they may book time on it."""
        name, names = person_of(view.pop("ids", []), view.get("people") or {})
        return {"name": name, "lead": bool(names & {n.lower() for n in view.get("leads") or []})}

    def data(self):
        with self.lock:  # one at a time: reading a project changes the working directory
            views = []
            for path in self.projects:
                try:
                    mark = self.fingerprint(path)
                    if self.cache.get(path, (None,))[0] != mark:
                        self.cache[path] = (mark, project_view(path, self.logs))
                    views.append(self.cache[path][1])
                except OSError as e:
                    views.append({"name": path.name, "path": str(path), "releases": [],
                                  "group": group_of({}, path), "tooling": {}, "live": "",
                                  "error": f"cannot read this folder: {e.strerror}"})
            self.loaded.set()
            views = [{**v, "where": short(Path(v["path"])) if self.logs else "", "access": self.access.get(v.get("repo"), {}),
                      "sync": self.synced.get(Path(v["path"]), {}), "seat": self.seat(dict(v)) if self.logs else {}, "ids": [],
                      "online": self.sites.get(v.get("site")) or {}} for v in views]
            return {"projects": views, "stages": STAGES, "tool": __version__, "me": self.me if self.logs else [],
                    "folder": self.folder if self.logs else ""}


def page_with(data):
    # "<" is escaped so commit text can never close the script tag it sits in.
    return DASHBOARD.replace("@DATA@", json.dumps(data).replace("<", "\\u003c"))


def serve(board, port):
    token = secrets.token_urlsafe(24)  # only our own page can read this, so only it can write

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            host, size = self.headers.get("Host") or "", self.headers.get("Content-Length") or ""
            if (host.rsplit(":", 1)[0] not in ("localhost", "127.0.0.1") or self.path != "/calendar"
                    or self.headers.get("Origin") != f"http://{host}"
                    or not secrets.compare_digest((self.headers.get("X-Stage8") or "").encode(), token.encode())
                    or not re.fullmatch(r"[0-9]{1,5}", size)):
                return self.send_error(403)
            try:
                ask = json.loads(self.rfile.read(int(size)))
                if not isinstance(ask, dict) or type(ask.get("project")) is not int \
                        or not 0 <= ask["project"] < len(board.projects):
                    raise Stage8Error("that project isn't on this dashboard")
                board.write(ask["project"], ask)
                code, said = 200, {}
            except Stage8Error as e:
                code, said = 400, {"error": str(e)}
            except (ValueError, OSError):
                code, said = 400, {"error": "that couldn't be saved"}
            body = json.dumps(said).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            with contextlib.suppress(ConnectionError):
                self.wfile.write(body)

        def do_GET(self):
            # Refuse other host names, so a website can't reach this through DNS tricks.
            name = (self.headers.get("Host") or "").rsplit(":", 1)[0]
            if name not in ("localhost", "127.0.0.1"):
                return self.send_error(403)
            if self.path == "/":
                body, kind = page_with({**board.data(), "updates": True, "token": token}), "text/html"
            elif self.path == "/data.json":
                body, kind = json.dumps(board.data()), "application/json"
            else:
                return self.send_error(404)
            body = body.encode()
            self.send_response(200)
            for k, v in (("Content-Type", kind + "; charset=utf-8"), ("Cache-Control", "no-store"),
                         ("Content-Length", str(len(body))), ("X-Frame-Options", "DENY"),
                         ("X-Content-Type-Options", "nosniff"),
                         ("Content-Security-Policy", "default-src 'none'; connect-src 'self'; "
                          "style-src 'unsafe-inline'; script-src 'unsafe-inline'")):
                self.send_header(k, v)
            self.end_headers()
            with contextlib.suppress(ConnectionError):
                self.wfile.write(body)

        def log_message(self, *args):
            pass

    for n in range(port, port + 10):
        try:
            server = http.server.ThreadingHTTPServer(("127.0.0.1", n), Handler)
            break
        except OSError:
            continue
    else:
        raise Stage8Error(f"ports {port} to {port + 9} are all in use: choose another with --port")
    print(f"Dashboard: http://localhost:{server.server_port}\n"
          "Only this computer can open it. It updates by itself. Press Ctrl+C to close it.",
          flush=True)
    for job in (board.watch_access, board.watch_records, board.watch_sites):
        threading.Thread(target=job, daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\ndashboard closed")
    finally:
        server.server_close()


def cmd_dashboard(a):
    projects = find_projects(a.folders)
    print(f"{len(projects)} project{'s' * (len(projects) != 1)}: "
          + ", ".join(p.name for p in projects), flush=True)
    if a.output:
        data = Board(projects, logs=False).data()  # logs can hold private details
        for p in data["projects"]:
            p["path"] = ""
        out = Path(START, a.output)
        out.write_text(page_with(data))
        print(f"wrote {out.name}: a snapshot you can share. It includes names and commit messages.")
    else:
        serve(Board(projects, logs=True), a.port)
    return 0


def cmd_tools(a):
    cfg = valid_config()
    pkg = Path("package.json")
    info = tooling(cfg, pkg.read_text() if pkg.exists() else "")
    print(f"{cfg['project']}, tier {cfg['tier']}\n")
    print(f"{'STAGE':<9} {'OWNER':<20} CHECKS AND TOOLS")
    for s in STAGES:
        x = info[s]
        lines = [f"{t['name']}: {', '.join(t['tools']) or t['command'].splitlines()[0][:60]}"
                 for t in x["steps"]] + [f"{n}: skipped with a reason" for n in x["waived"]]
        for i, line in enumerate(lines or ["nothing needed"]):
            print(f"{s if not i else '':<9} {(x['owner'] or 'nobody') if not i else '':<20} {line}")
    return 0


def set_top_level(cfg, key, value):
    """Change one line of the configuration, and only if the result means what we intend."""
    text, want = Path(CONFIG).read_text(), json.dumps(value, ensure_ascii=False)
    new, n = re.subn(rf"(?m)^{key}:.*$", lambda m: f"{key}: {want}", text)
    if not n:
        new, n = re.subn(r"(?m)^(tier:.*)$", lambda m: f"{m[1]}\n{key}: {want}", text)
    if n != 1 or yaml.load(new, StrictLoader) != {**cfg, key: value}:
        raise Stage8Error(f"could not edit {CONFIG} safely: add `{key}: {want}` near the top yourself")
    Path(CONFIG).write_text(new)


def cmd_assign(a):
    """Set an owner by editing one line, so comments and layout in the file survive."""
    cfg = valid_config()
    if not names_in(a.owner):
        raise Stage8Error("the owner must be a name")
    who, a.owner = ", ".join(a.owner), a.owner[0] if len(a.owner) == 1 else a.owner
    text, want = Path(CONFIG).read_text(), json.dumps(a.owner, ensure_ascii=False)
    if a.stage == "all":
        set_top_level(cfg, "owner", a.owner)
        print(f"{who} now looks after every stage without its own owner: commit {CONFIG}")
        return 0
    else:
        block = re.search(rf"(?m)^(  {a.stage}:)[ \t]*(\{{\}})?[ \t]*(#.*)?\n((?:[ \t]{{3,}}.*\n|[ \t]*\n)*)",
                          text + "\n")
        n = 0
        if block:
            body = re.sub(r"(?m)^    owner:.*\n", "", block[4])
            note = f" {block[3]}" if block[3] else ""
            new = (text + "\n")[:block.start()] + f"{block[1]}{note}\n    owner: {want}\n{body}" \
                + (text + "\n")[block.end():]
            new, n = new.rstrip("\n") + "\n", 1
        cfg["stages"][a.stage] = {**(cfg["stages"][a.stage] or {}), "owner": a.owner}
    try:
        ok = n == 1 and yaml.load(new, StrictLoader) == cfg
    except yaml.YAMLError:
        ok = False
    if not ok:
        raise Stage8Error(f"could not edit {CONFIG} safely: add `owner: {want}` "
                          f"under {a.stage} yourself")
    Path(CONFIG).write_text(new)
    print(f"{who} now looks after {a.stage}: commit {CONFIG}")
    return 0


def set_block(cfg, key, value):
    """Write one top-level mapping, leaving the rest of the file alone."""
    block = f"{key}:\n" + "".join(
        f"  {json.dumps(n, ensure_ascii=False)}: {json.dumps(v, ensure_ascii=False)}\n"
        for n, v in value.items())
    text = Path(CONFIG).read_text().rstrip("\n") + "\n"
    new, n = re.subn(rf"(?m)^{key}:.*\n((?:[ \t]+.*\n)*)", lambda m: block, text)
    if not n:
        new = text + "\n" + block
    if n > 1 or yaml.load(new, StrictLoader) != {**cfg, key: value}:
        raise Stage8Error(f"could not edit {CONFIG} safely: add this yourself\n{block}")
    Path(CONFIG).write_text(new)


def cmd_person(a):
    """Say who someone is: their role, and which emails and usernames are theirs."""
    cfg = valid_config()
    if not is_name(a.name) or not all(map(is_name, a.also)) or (a.role and not is_name(a.role)):
        raise Stage8Error("names, roles, emails and usernames can't be empty")
    if not a.also and not a.role:
        raise Stage8Error("say something about them: a --role, or their emails and usernames")
    people, roles = dict(cfg.get("people") or {}), dict(cfg.get("roles") or {})
    if a.also:
        people[a.name] = list(dict.fromkeys([*(people.get(a.name) or []), *a.also]))
    if a.role:
        roles[a.name] = a.role
    new = {**cfg, **({"people": people} if people else {}), **({"roles": roles} if roles else {})}
    if errors := validate(new)[0]:
        raise Stage8Error("\n".join(errors))
    if a.also:
        set_block(cfg, "people", people)
        cfg["people"] = people
        print(f"{a.name} is also {', '.join(people[a.name])}")
    if a.role:
        set_block(cfg, "roles", roles)
        print(f"{a.name} is {a.role}")
    print(f"commit {CONFIG}")
    return 0


def cmd_lead(a):
    """Say who can book people's time on this project."""
    cfg = valid_config()
    if not names_in(a.name):
        raise Stage8Error("the lead must be a name")
    set_top_level(cfg, "lead", a.name[0] if len(a.name) == 1 else a.name)
    print(f"{', '.join(a.name)} can now book meetings and work: commit {CONFIG}")
    return 0


def cmd_site(a):
    cfg = valid_config()
    if errors := validate({**cfg, "site": a.url})[0]:
        raise Stage8Error("\n".join(errors))
    set_top_level(cfg, "site", a.url)
    print(f"the dashboard will check {a.url} every minute: commit {CONFIG}")
    return 0


TEMPLATE = """\
What this project is, who it is for, and the problem it solves. Two or three sentences.

## Goals

- What success looks like

## Requirements

Tick these off as they are done. Put a ticket number in one, like SHOP-101, and the dashboard
shows how far it has got.

- [ ] The first thing it must do
- [ ] The next thing

## Not included

- What this project won't do

## Links

- [Designs](https://example.com)
"""


def cmd_brief(a):
    path = Path(BRIEF)
    if path.exists():
        print(f"{BRIEF} is already there: edit it, then commit it")
        return 0
    path.parent.mkdir(exist_ok=True)
    path.write_text(TEMPLATE)
    print(f"wrote {BRIEF}: fill it in and commit it, and everyone will see it on the dashboard")
    return 0


SUGGEST = {"intent": "intent", "ticket": "ticket", "committed": "committed", "branch": "branch",
           "review": "review", "lint": "syntax", "tag": "tag", "version": "version",
           "changelog": "changelog"}


def cmd_tier(a):
    cfg = load_config()
    if a.number is None:
        print(f"tier {cfg.get('tier')}")
        return 0
    errors, gaps = validate(cfg, a.number)
    for e in errors:
        print(f"- {e}")
    if gaps:
        print(f"To reach tier {a.number}, add these to {CONFIG} (or waive them with a reason):\n")
        for s in STAGES:
            names = [n for g, n in gaps if g == s]
            if names:
                print(f"  {s}:")
            for n in names:
                print(f"    {n}: " + (f"{{use: {SUGGEST[n]}}}" if n in SUGGEST
                                      else "<your command>"))
    if errors or gaps:
        return 1
    if not a.set:
        print(f"ready for tier {a.number}: apply it with `stage8 tier {a.number} --set`")
        return 0
    text, n = re.subn(r"(?m)^tier:[ \t]*\d+", f"tier: {a.number}", Path(CONFIG).read_text())
    if n != 1:
        raise Stage8Error(f"could not find a single 'tier:' line in {CONFIG}; edit it by hand")
    Path(CONFIG).write_text(text)
    print(f"tier is now {a.number}: commit {CONFIG}")
    return 0


def cmd_sync(a):
    if a.always:
        cfg = valid_config()
        set_top_level(cfg, "sync", a.remote)
        print(f"every `stage8 run` will now share its records through {a.remote}: commit {CONFIG}")
    pull_records(a.remote)
    print(f"records synced with {a.remote}" if push_records(a.remote) else "no records to sync yet")
    return 0


def detect():
    """Look at the repository and choose starting commands. Returns (kind, commands, ignores)."""
    cmds, ignore, kind = {}, [], "generic"
    if Path("package.json").exists():
        kind, ignore = "node", ["node_modules/"]
        try:
            pkg = json.loads(Path("package.json").read_text())
            scripts = pkg.get("scripts") or {}
            deps = {**(pkg.get("dependencies") or {}), **(pkg.get("devDependencies") or {})}
        except (ValueError, AttributeError, TypeError):
            scripts, deps = {}, {}
        install = "npm ci" if Path("package-lock.json").exists() else ""
        if "build" in scripts:
            cmds["build.package"] = " && ".join(filter(None, [install, "npm run build"]))
            folder = "build" if "react-scripts" in deps else "dist" if "vite" in deps else ""
            if folder:
                cmds["build.artifacts"] = [folder]
                ignore.append(folder + "/")
        elif install:
            cmds["build.install"] = install
        if "lint" in scripts:
            cmds["test.lint"] = "npm run lint"
        if "test" in scripts and "no test specified" not in scripts["test"]:
            cmds["test.unit"] = "npm test"
    elif Path("go.mod").exists():
        kind = "go"
        cmds = {"build.package": "go build ./...", "test.lint": "go vet ./...",
                "test.unit": "go test ./..."}
    elif Path("Cargo.toml").exists():
        kind, ignore = "rust", ["target/"]
        cmds = {"build.package": "cargo build --release", "test.unit": "cargo test"}
    elif Path("pyproject.toml").exists() or Path("requirements.txt").exists() \
            or any(Path(".").glob("*.py")):
        kind, ignore = "python", ["__pycache__/", ".pytest_cache/"]
        if any(Path(".").glob("tests/test_*.py")) or any(Path(".").glob("test_*.py")):
            cmds["test.unit"] = "python3 -m pytest -q"
    return kind, cmds, ignore


def cmd_init(a):
    if Path(CONFIG).exists():
        raise Stage8Error(f"{CONFIG} already exists")
    kind, cmds, ignore = detect()
    project = re.sub(r"[^\w.-]+", "-", a.project or Path.cwd().name)
    main = branch_name() or "main"

    def cmd(key):
        text = cmds[key]
        if "\n" in text:
            return "|\n" + "\n".join("      " + l for l in text.splitlines())
        return json.dumps(text)

    out = ["# All eight stages are fixed. What runs inside each one is up to you.",
           "# See what a higher tier needs: stage8 tier 2",
           "stage8: 1", f"project: {json.dumps(project)}", "tier: 1",
           f"default_branch: {json.dumps(main)}", "", "stages:"]
    for s in STAGES:
        names = [n for n in REQUIRED[s][1]]
        names += [k.split(".")[1] for k in cmds if k.startswith(s + ".")
                  and k.split(".")[1] not in names]
        lines, waive = [], []
        for n in names:
            if n == "artifacts":
                lines.append(f"    artifacts: {json.dumps(cmds['build.artifacts'])}")
            elif f"{s}.{n}" in cmds:
                lines.append(f"    {n}: {cmd(f'{s}.{n}')}")
            elif n in SUGGEST:
                lines.append(f"    {n}: {{use: {SUGGEST[n]}}}")
            else:
                why = {"push": "no deploy target yet", "ping": "nothing to ping yet"}[n]
                waive.append(f"      {n}: {why}")
        if waive:
            lines += ["    waive:"] + waive
        out += [f"  {s}:" + ("" if lines else " {}")] + lines
    Path(CONFIG).write_text("\n".join(out) + "\n")
    print(f"wrote {CONFIG} (tier 1, detected: {kind})")
    gi = Path(".gitignore")
    have = gi.read_text() if gi.exists() else ""
    new = [i for i in ignore if i not in have.splitlines() and i.rstrip("/") not in have.splitlines()]
    if new:
        gi.write_text(have + ("\n" if have and not have.endswith("\n") else "")
                      + "\n".join(new) + "\n")
        print(f"added to .gitignore: {', '.join(new)}")
    if Path("vercel.json").exists():
        print("nothing will be deployed yet; to deploy to Vercel, see `stage8 recipe vercel --help`")
    print('next: stage8 plan "what and why", commit, then stage8 run')
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(prog="stage8", description=__doc__)
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("init", help="write a working tier 1 config for this repository")
    c.add_argument("--project")
    c.set_defaults(fn=cmd_init)
    c = sub.add_parser("plan", help="record the intent behind the next change")
    c.add_argument("intent")
    c.add_argument("--ticket")
    c.set_defaults(fn=cmd_plan)
    c = sub.add_parser("run", help="run the stages this commit has not passed yet")
    c.add_argument("--to", choices=STAGES, default=STAGES[-1], help="stop after this stage")
    c.add_argument("--from", dest="from_", choices=STAGES, help="repeat from this stage")
    c.add_argument("-v", "--verbose", action="store_true", help="show output of passing steps")
    c.add_argument("--unsigned", action="store_true",
                   help="check only: record nothing, for pull requests without a signing key")
    c.set_defaults(fn=cmd_run)
    c = sub.add_parser("status", help="show where a commit stands")
    c.add_argument("commit", nargs="?", default="HEAD")
    c.add_argument("--json", action="store_true")
    c.set_defaults(fn=cmd_status)
    c = sub.add_parser("verify", help="exit 0 only if a commit passed and its record is intact")
    c.add_argument("commit", nargs="?", default="HEAD")
    c.add_argument("--through", choices=STAGES, default=STAGES[-1])
    c.add_argument("--signed", action="store_true",
                   help="also require trusted signatures (always on for tier 3)")
    c.add_argument("--signers", default=SIGNERS, help="trusted keys (default: %(default)s)")
    c.set_defaults(fn=cmd_verify)
    c = sub.add_parser("report", help="write an evidence report of what reached production")
    c.add_argument("--since", type=dt.date.fromisoformat, metavar="YYYY-MM-DD")
    c.add_argument("--until", type=dt.date.fromisoformat, metavar="YYYY-MM-DD")
    c.add_argument("-o", "--output", help="a .html, .csv or .json file")
    c.add_argument("--signers", default=SIGNERS, help="trusted keys (default: %(default)s)")
    c.set_defaults(fn=cmd_report)
    c = sub.add_parser("tools", help="list each stage's tools and owner")
    c.set_defaults(fn=cmd_tools)
    c = sub.add_parser("assign", help="say who looks after a stage")
    c.add_argument("stage", choices=STAGES + ["all"])
    c.add_argument("owner", nargs="+", help="a person or team, or several")
    c.set_defaults(fn=cmd_assign)
    c = sub.add_parser("person", help="give someone a role, or join up their emails and usernames")
    c.add_argument("name")
    c.add_argument("also", nargs="*", help="their emails and GitHub username")
    c.add_argument("--role", help="what they do, like \"Product manager\"")
    c.set_defaults(fn=cmd_person)
    c = sub.add_parser("lead", help="say who can book people's time on the dashboard")
    c.add_argument("name", nargs="+", help="a person, or several")
    c.set_defaults(fn=cmd_lead)
    c = sub.add_parser("brief", help="write down what the project is for and what it must do")
    c.set_defaults(fn=cmd_brief)
    c = sub.add_parser("site", help="set the live address, so the dashboard can say if it is online")
    c.add_argument("url")
    c.set_defaults(fn=cmd_site)
    c = sub.add_parser("dashboard", help="see your projects and releases in a browser")
    c.add_argument("folders", nargs="*", help="projects to show (default: this one, or every "
                                              "project in this folder)")
    c.add_argument("--port", type=int, default=8808)
    c.add_argument("-o", "--output", help="write a snapshot to this .html file instead")
    c.set_defaults(fn=cmd_dashboard)
    c = sub.add_parser("sign-with", help="sign records on this machine with an SSH key")
    c.add_argument("key")
    c.add_argument("--as", dest="name", help="signer name (default: your git email)")
    c.set_defaults(fn=cmd_sign_with)
    c = sub.add_parser("trust", help="trust someone else's (or CI's) public key")
    c.add_argument("name")
    c.add_argument("pubkey")
    c.set_defaults(fn=cmd_trust)
    c = sub.add_parser("ci", help="add a GitHub Actions workflow and a copy of stage8")
    c.add_argument("--force", action="store_true")
    c.set_defaults(fn=cmd_ci)
    c = sub.add_parser("recipe", help="add tested deploy, check and rollback commands for a host",
                       description="Writes ci/vercel.sh and prints the stage8.yaml lines to add.")
    c.add_argument("host", choices=["vercel"])
    c.add_argument("--project", required=True, help="the Vercel project name")
    c.add_argument("--site", required=True, help="its public address, like my-app.vercel.app")
    c.add_argument("--folder", default="build", help="the finished build (default: %(default)s)")
    c.add_argument("--force", action="store_true")
    c.set_defaults(fn=cmd_recipe)
    c = sub.add_parser("tier", help="show what a tier still needs, or switch to it")
    c.add_argument("number", nargs="?", type=int, choices=(1, 2, 3))
    c.add_argument("--set", action="store_true")
    c.set_defaults(fn=cmd_tier)
    c = sub.add_parser("sync", help="share records through a git remote")
    c.add_argument("remote", nargs="?", default="origin")
    c.add_argument("--always", action="store_true",
                   help="from now on, share after every run and keep the dashboard up to date")
    c.set_defaults(fn=cmd_sync)
    a = p.parse_args(argv)
    # A cancelled CI job sends SIGTERM: treat it like Ctrl-C so steps are stopped and recorded.
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        if a.fn is cmd_dashboard:  # looks after several repositories, so it needn't be in one
            global START
            START = os.getcwd()
        else:
            enter_repo()
        return a.fn(a)
    except Stage8Error as e:
        print(f"stage8: {e}", file=sys.stderr)
        return 2
    except BrokenPipeError:  # the reader went away, as with `stage8 tools | head`
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 0
    except KeyboardInterrupt:
        print("\nstage8: interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
