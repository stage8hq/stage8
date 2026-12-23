# stage8

## Ship properly from day one

**For small teams that plan to grow up. Never start again when enterprise customers arrive.**

Keep the tools you have. stage8 takes every change through the same eight checkpoints, keeps the record
in your own repository, and can put the old version back if a release goes wrong.

    plan → code → build → test → release → deploy → operate → monitor

![How stage8 works for a team](https://raw.githubusercontent.com/stage8hq/stage8/main/docs/how-stage8-works.gif)

![The stage8 dashboard, showing how far each commit got](https://raw.githubusercontent.com/stage8hq/stage8/main/docs/dashboard.png)

- **Start in minutes.** `stage8 init` sets up a new project that runs straight away.
- **Keep your tools.** Every step is a command you choose, so there is nothing to migrate.
- **Grow without starting again.** Begin with 6 checks and add more as you need them, up to the 27 of
  tier 3. The stages, and your history, stay the same.
- **See it all.** `stage8 dashboard` shows what is live, what failed, who owns what, and links to the
  original tools.
- **Own the record.** It lives in your git repository, not in someone else's service.

It is early. It has been used for real on one React site deployed to Vercel and one project released
by GitHub Actions, both at tier 1. Tiers 2 and 3 are tested but have not yet been used on a live
project. If you try it, please open an issue and say what got in your way.

## Quick start

Needs Python 3.9+, git and [pipx](https://pipx.pypa.io). macOS or Linux; Windows through WSL.

```sh
pipx install stage8

cd your-project
stage8 init              # detects Node, Python, Go or Rust and writes stage8.yaml
stage8 plan "Let people reset their password"
git add -A && git commit -m "feat: password reset"
stage8 run
stage8 dashboard
```

`init` never sets up a deployment. You add that yourself when you are ready.

## Deploying to Vercel

```sh
stage8 recipe vercel --project my-app --site my-app.vercel.app
```

This writes `ci/vercel.sh` and prints the lines to add to `stage8.yaml`. It uploads the build folder
that was tested, checks that the live site is running that exact commit, and puts the previous
version back if a check fails. It has been used on a real React site on Vercel. It suits static
sites; it does not upload `vercel.json`, so redirects and functions defined there won't apply.

## Tiers

A tier is a list of named steps you must supply. Tier 3 also requires signed records.

| Stage | Tier 1 | Tier 2 adds | Tier 3 adds |
|---|---|---|---|
| plan | intent | ticket | compliance |
| code | committed | branch | review |
| build | | package | sign |
| test | lint | unit | e2e, sast, load |
| release | tag | version | changelog |
| deploy | push | rollback | canary |
| operate | | config | scaling, flags, secrets |
| monitor | ping | alerts | traces, feedback |

The `tier` setting is a promise: runs must meet it. The dashboard shows the tier a project has
**earned**, which is the highest one its latest finished run really met. A project set to tier 1 that
does everything tier 2 asks is shown as tier 2.

`stage8 tier 3` prints exactly what you are missing. `stage8 tier 3 --set` switches once nothing is.
stage8 checks that a `load` step exists and passes. It can't tell whether it is a good load test.

## Configuration

`stage8.yaml` sits in the root of the repository. See `examples/tier3.yaml` for a full one.

```yaml
stages:
  build:
    package: npm run build            # a shell command
    artifacts: [dist]                 # hashed now, checked again before deploy
  test:
    lint: {use: syntax}               # a built-in
    unit: {run: npm test, timeout: 600}
    smoke: ./smoke.sh                 # extra steps are fine
    waive:
      load: {reason: "no traffic yet", until: 2027-03-31}
```

**Waivers** are how a required step gets skipped. They need a reason, they show up in the record,
and once the `until` date passes, runs are blocked. At tier 3 the date is compulsory.

**Built-ins:** `intent`, `ticket` (option `pattern`), `committed`, `branch`, `review`, `syntax`,
`tag`, `version`, `changelog`, `ping` (options `url`, `retries`, `timeout`).

## Plugging in tools

There are no adapters to maintain. A step is a command, and the contract is:

- Exit 0 means it passed.
- It can read `S8_SHA`, `S8_SHORT_SHA`, `S8_PROJECT`, `S8_TIER`, `S8_BRANCH`, `S8_STAGE`, `S8_STEP`,
  and `S8_PREVIOUS_SHA` (the last ancestor that finished all eight stages; empty the first time).
- Writing `key=value` to the file `$S8_OUTPUT` gives later steps `$S8_OUT_KEY`. Outputs go into the
  shared record, so never write a secret there.

## How a run behaves

- A run needs a clean working tree, so the SHA fully describes what ran, configuration included.
- Run again after a failure and it resumes at the stage that failed. A new commit starts over.
- `--from STAGE` repeats a stage and reopens everything after it. You can't jump ahead.
- If deploy, operate or monitor fails, `deploy.rollback` runs.
- The next `stage8 plan` links itself to that failure, which closes the loop back to stage 1.
- From tier 2, a plan that has already shipped can't be used again.

## The record

Results are stored as git notes (`refs/notes/stage8`), so recording never changes the SHA. Each
entry includes the hash of the one before it. Logs stay on the machine in `.git/stage8/`; the record
holds only their hashes.

```sh
stage8 verify --through release   # exit 0 only if it passed and the record is intact
stage8 status HEAD~1 --json
stage8 sync                       # share records through `origin`
```

`verify` catches accidental damage, hand edits, and two machines recording the same commit at once.

### Signing

Signing stops someone rewriting a record from scratch. It uses SSH keys and is required at tier 3.

```sh
ssh-keygen -t ed25519 -f ~/.ssh/stage8      # a key just for this
stage8 sign-with ~/.ssh/stage8              # sign on this machine, and trust the key
stage8 trust ci ci-key.pub                  # trust another machine
git add .stage8/signers && git commit -m "chore: trust signing keys"
stage8 verify --signed
```

Signatures can't reveal that a record, or its latest entries, was deleted. Restrict who can push
`refs/notes/stage8`. SPEC.md section 7 lists the other limits.

The `review` built-in trusts a `Reviewed-by:` line in the commit message, which anyone can type.
For real enforcement, replace it with a command that asks your code host. The line has
to be on the commit that ships, so squash and merge commits need it too, and GitHub's temporary
pull request merge commits never have it.

## Dashboard

```sh
stage8 dashboard
```

Opens a page on your own computer, usually at http://localhost:8808. Run it in a project to see that
one, or in the folder that holds your projects to see them all. Each folder that holds repositories
is shown as a group. To group projects kept elsewhere, add `group: My product` to each
`stage8.yaml`. You can filter by group, person and status, or search. Searching for a ticket finds
one feature across every project. It shows how far each commit got,
what is live, and why anything failed. It follows runs as they happen. Give it your live
address with `stage8 site https://example.com` and it also checks once a minute whether the site is
online. The check is made from your computer, and only while the dashboard is open.

`stage8 dashboard -o board.html` writes a snapshot to share. Snapshots leave out logs and folder
names, but include people's names, email addresses and commit messages.

### Availability

```sh
stage8 lead "Amira"               # who can book people's time; commit stage8.yaml afterwards
stage8 sync --always              # share hours, bookings and records with the team
```

Each project has an Availability tab, a heatmap of the week. The darker the hour, the more people are
free. Everyone drags across their own hours and locks them in. The lead picks a time, sees who is free,
and locks in a meeting or a piece of work, for the whole project or for one run and checkpoint. Without
a `lead`, whoever looks after the plan stage can book. A booking also shows on the run and on each
person's profile, and can be added to any calendar app as an `.ics` file.

- Nobody is notified. People see a booking when they open the dashboard.
- Hours are stored in the repository, in `refs/notes/stage8-calendar`, and old ones stay in its history.
  Anyone who can read the repository can read them, so think twice in a public one.
- The dashboard only lets people change their own hours, and only the lead book. Someone who can push
  to the repository could still write to it by hand. Hours and bookings are for planning, not evidence.
- Snapshots leave hours and bookings out.

## Tools and owners

```sh
stage8 tools                      # which tool each stage uses, and who looks after it
stage8 assign all "Amira"         # default owner for the project
stage8 assign deploy "Priya" "Sam"  # one stage; people or teams
stage8 person "Priya" --role "Head of platform"
```

The dashboard shows the same, and names the tools behind past releases too. Tool names are worked
out from your commands. If one is missing, name it: `sast: {run: ./scan.sh, tool: Our scanner}`.

### The brief

`stage8 brief` creates `.stage8/brief.md`: what the project is for, its goals, and its requirements.
It is kept with the code and shown on the dashboard. Tick requirements off as `- [x]`. If one names a
ticket, the dashboard shows how far that ticket has got.

### People

Every person has a page on the dashboard: their projects, the stages they look after, their recent
work and their access. If someone appears under two names, join them up:

```sh
stage8 person "Amira" amira@example.com amira-dev    # their emails and GitHub username
```

Access is read from its real source, not set here. GitHub roles come from GitHub, through the `gh`
tool, and need permission to change the repository. "Trusted to sign" comes from `.stage8/signers`.
stage8 has no logins, so it can show who has access but can't grant or refuse it.

### Links to the original

Add a `link` to any step and the dashboard links each release to the real thing:

```yaml
plan:
  ticket: {use: ticket, link: "https://acme.atlassian.net/browse/{ticket}"}
deploy:
  push: {run: bash ci/vercel.sh push, link: "https://{deployed}"}
```

`{sha}`, `{short_sha}`, `{ticket}`, `{version}` and anything a step wrote to `$S8_OUTPUT` can go in the
braces. If a tool reports its own address, write that out and use it alone: `link: "{report}"`.
Under each stage of a run, the dashboard shows what did it and links there: the ticket, the commit, the
test tool, the version, the deployment. Where a step has no `link`, it links to the automation run that
did it. Commits link to GitHub, GitLab or Bitbucket by themselves once pushed. stage8 stores the link and the
result, not a copy of what is behind it, so people still need their own access to that tool.

An owner is a label for people to read. It doesn't control who can run a stage.

## Sharing with a team

```sh
stage8 sync --always      # then commit stage8.yaml
```

From then on, `stage8 run` fetches everyone's records before it starts and sends yours when it ends.
An open dashboard fetches every 30 seconds and says when it last managed to. It never sends
anything. If you are offline the run carries on, and tells you the records are only on your computer.

Records travel through the git remote, so anyone who can push to it can share them. Your commits are
still yours to push. For an official record, let one place do the releases: see GitHub Actions below.

## Evidence report

```sh
stage8 report --since 2026-10-01 --until 2026-12-31      # .html; or -o changes.csv / .json
```

Lists every deployment with its reason, author, reviewer, tests, waivers, outcome and signature,
then any commits that never shipped through stage8. Open the HTML and print it to get a PDF. It is
supporting evidence for an audit, not a certification.

## GitHub Actions

`stage8 ci` writes the workflow and copies `stage8.py` into `tools/`. Pull requests run through
`test` without recording anything. Pushes to the default branch run all eight stages. For signed
records, put the private key in a repository secret named `STAGE8_SIGNING_KEY`.

A squash or merge creates a new SHA, so `main` runs all the stages again on what actually ships.

## The words stage8 uses

    group → project → run → checkpoint → check

A **run** is one commit going through the eight stages. A **checkpoint** is one stage of one run: the
smallest complete piece of a delivery, with what was done, for which change, by whom, where, when, and
whether it passed. It passes when all of its **checks** do. On the dashboard each dot is a checkpoint.
Click a dot to open that one, or the run to open all eight.

## How it maps to GitHub

| In stage8 | On GitHub |
|---|---|
| Group | Usually an organisation. In stage8 it is a folder of repositories, or a `group:` name |
| Project | A repository (not GitHub's planning boards, which are also called Projects) |
| Ticket | An issue |
| Run | A commit, and the Actions run that released it |
| Checkpoint | One stage of that run. GitHub has no name for it |

## The spec

The stages, tiers and record format are written down in [SPEC.md](https://github.com/stage8hq/stage8/blob/main/SPEC.md), so anyone can build a
compatible tool. It is a draft, and will change with what early users find.

## Tests

    python3 -m unittest discover tests

## Changes

**0.15.1** fixes a test that stopped 0.15.0 from being published. Nothing else changed.

**0.15.0** adds the Availability tab: who is free, and meetings or work booked by the lead.

**0.14.0** names the checkpoint, and opens one at a time on the dashboard.

**0.13.0** shows the tier each project has earned from its runs, groups by folder throughout, and puts
each project's repository under its name.

**0.12.1** shows each person's role beside their name.

**0.12.0** shows where each stage of a run was done, and records which machine ran it.

**0.11.1** renames the Releases tab to Runs, since it also lists commits that never shipped.

**0.11.0** adds online checks, project briefs, roles, and more than one person on a stage.

**0.10.0** redesigns the dashboard: a sidebar, light and dark modes, and who looks after each stage
above its column.

**0.9.4** is the first version on PyPI.

**0.9.3** uses neutral names in the examples.

**0.9.2** rewrites this page.

**0.9.1** fixes the GitHub Actions workflow and a confusing dashboard message.

**0.9.0** adds automatic sharing of records.

**0.8.0** adds a page for each person, with their real access.

**0.7.0** adds groups, search and filters to the dashboard.

**0.6.0** adds links from each release to the tools behind it.

**0.5.1** fixes the order of releases made within the same second.

**0.5.0** adds `tools`, `assign`, and both on the dashboard.

**0.4.0** adds `dashboard`.

**0.3.0** adds `recipe vercel`. `init` no longer sets up production deploys: its Vercel setup checked
an address that is often behind a login, and couldn't release after a rollback. Reports now say
"Replaced" for releases that are no longer live, and point out commits that had no new plan.

**0.2.1** tidies wording.

**0.2.0** adds the written spec, signing, `report` and `ci`. Tier 3 now requires signing. Records
made by 0.1.0 are not readable; run those commits again.

## Licence

[Apache 2.0](https://github.com/stage8hq/stage8/blob/main/LICENSE). stage8 is made by eebsoh.
