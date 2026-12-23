# The stage8 specification

Version 1, draft. Released with stage8 0.2.0, which is the reference implementation.

MUST, SHOULD and MAY have their RFC 2119 meanings. Any tool may implement this document. A tool
that follows sections 1 to 5 may say it conforms to "stage8 spec 1".

## 1. Stages

Delivery MUST pass through these eight stages in this order:
`plan`, `code`, `build`, `test`, `release`, `deploy`, `operate`, `monitor`.

A tool MUST NOT let a project remove, rename, add or reorder stages. A stage MUST NOT start until
every stage before it is satisfied for the same commit. A stage is satisfied when its latest
status is `passed`, `waived` or `noop`.

One stage of one run is a **checkpoint**. Each entry in the record (section 5) describes one attempt at
one checkpoint.

## 2. Steps and tiers

A stage contains named steps. A project declares one tier, and MUST supply or waive every step
that tier requires. Tiers are cumulative.

| Stage | Tier 1 | Tier 2 adds | Tier 3 adds |
|---|---|---|---|
| plan | `intent` | `ticket` | `compliance` |
| code | `committed` | `branch` | `review` |
| build | none | `package` | `sign` |
| test | `lint` | `unit` | `e2e`, `sast`, `load` |
| release | `tag` | `version` | `changelog` |
| deploy | `push` | `rollback` | `canary` |
| operate | none | `config` | `scaling`, `flags`, `secrets` |
| monitor | `ping` | `alerts` | `traces`, `feedback` |

- Projects MAY add steps of their own.
- When both are present, `canary` MUST run before `push`. Other required steps run in table order.
- `rollback` MUST run only when `deploy`, `operate` or `monitor` fails after a deployment began.
- A tool MUST check that required steps are present before it runs anything.
- A project MAY name the `group` it belongs to. It and each stage MAY name an `owner`, or a list of them, and a step MAY name its `tool` and a web `link`.
  These are descriptive. None affects whether a stage passes. A stage's own owner takes precedence over the project's.
- A tool MAY report the tier a finished run met, which can differ from the one the project declares.
  A waived step counts only up to the declared tier.
- This document defines step names, not quality. Passing `load` means a step named `load` passed.

A **waiver** replaces a required step with a written reason. It MAY have an end date, and MUST have
one at tier 3. An expired waiver MUST block runs. Waivers MUST appear in the record.

## 3. The commit

- A run describes exactly one commit. The working tree MUST match that commit when the run starts.
- Configuration MUST be read from that same commit.
- Up to the end of `release`, a stage that alters the source MUST fail.
- Artifacts are hashed after `build`. If they differ when `deploy` starts, `deploy` MUST fail.
- At tier 2 and above, `build` MUST identify its result, by artifact hashes or a `digest` output.

## 4. The step contract

A step is a command. Exit status 0 is a pass and anything else is a failure. The tool MUST set
`S8_SHA`, `S8_SHORT_SHA`, `S8_PROJECT`, `S8_TIER`, `S8_BRANCH`, `S8_STAGE`, `S8_STEP`,
`S8_PREVIOUS_SHA` and `S8_OUTPUT`. A step MAY append `key=value` lines to the file named by
`S8_OUTPUT`, where a key matches `[a-z][a-z0-9_]*`. Later steps receive each one as `S8_OUT_KEY`.

## 5. The record

The record for a commit is a git note on it under `refs/notes/stage8`: one JSON object per line.
Line order carries no meaning. Entries are ordered by `seq`.

| Field | Meaning |
|---|---|
| `v` | Record version: 1 |
| `seq` | Position, from 0, with no gaps |
| `prev` | `hash` of the previous entry, or an empty string for the first |
| `sha` | Full commit SHA |
| `at` | UTC time, RFC 3339 |
| `actor`, `tool` | Who ran it, and with what |
| `ran_on` | Optional. Where it ran: a `name`, and a `url` for that automation run if there is one |
| `stage`, `tier` | Which stage, and the project's tier at the time |
| `status` | `passed`, `waived`, `noop`, `failed`, `rolled_back` or `rollback_failed` |
| `steps` | List of `name`, `status`, and `ms` with `log_sha256`, or `reason` with optional `until` |
| `outputs`, `artifacts`, `error` | Present only when there is something to say |
| `hash` | See below |
| `sig` | Optional below tier 3, required at tier 3 |

**State.** Apply entries in order. An entry for a stage replaces that stage's state and clears every
later stage.

**Hash.** Remove `hash` and `sig`. Serialise as JSON with keys sorted at every level, no spaces,
and non-ASCII characters escaped as `\uXXXX`. Numbers MUST be integers. `hash` is the lowercase
hexadecimal SHA-256 of that text. This entry is a test vector:

```json vector
{
  "v": 1,
  "seq": 0,
  "prev": "",
  "sha": "0123456789abcdef0123456789abcdef01234567",
  "at": "2027-01-01T09:00:00+00:00",
  "actor": "zoë@example.com",
  "tool": "example/1",
  "stage": "plan",
  "tier": 1,
  "status": "passed",
  "steps": [
    {
      "name": "intent",
      "status": "passed",
      "ms": 12,
      "log_sha256": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    }
  ],
  "hash": "cc4dced490cf7f75162e47adc4e74e5df101217b0ffd13f47c00e0967046da75"
}
```

**Signature.** `sig` is an armored OpenSSH signature (`ssh-keygen -Y sign`) over the text of `hash`,
with namespace `stage8`. Trusted keys are listed in OpenSSH `allowed_signers` format, by default in
`.stage8/signers`.

**Checking.** A verifier MUST reject a record with a gap, a repeated `seq`, a wrong `prev`, `sha` or
`hash`, or an unknown `v`. If any entry is tier 3, it MUST also reject missing or untrusted
signatures.

## 6. The calendar (optional)

A tool MAY share people's free hours and bookings. They live apart from the record, in one git note
under `refs/notes/stage8-calendar` on the blob whose content is `stage8 calendar` and a newline. A
verifier MUST ignore them. Each line is a JSON object with `v` (1), a unique `id`, `at`, `by` and `type`.
`times` is a list of `[start, end]` pairs in UTC, on the half hour, like `2027-01-04T09:30Z`.

| `type` | Also has |
|---|---|
| `hours` | `times`, and `free`: true or false. Applied in order of `at` |
| `booking` | `times`, `kind` (`meeting` or `work`), `title`, `with` (names), `run` (a commit SHA or empty), `stage` (or empty) |
| `cancel` | `booking`: the `id` it removes |

Tools MUST skip lines they don't understand.

## 7. Security limits

- A holder of a trusted key can sign anything. Give the key only to the machine that ships.
- Someone who can push notes can delete a record, or its most recent entries, without leaving a
  broken chain. Restrict pushes to `refs/notes/stage8`, and keep a copy elsewhere for audit use.
- `.stage8/signers` is protected only by review of the repository. An auditor SHOULD verify against
  their own copy (`--signers`).

## 8. Changing this document

Fixes that don't alter meaning keep the version. A change to the stages, the table in section 2 or
the record format needs a new version number, and tools MUST reject versions they don't know.
