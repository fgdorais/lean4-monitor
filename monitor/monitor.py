"""Lean project monitor.

Checks that the Lean projects listed in `projects.toml` are on a current
toolchain, green at the head of each branch, and pin their dependencies at the
current head of the branch they track, without building any of them. All data
comes from what the projects publish: `lean-toolchain`, `lake-manifest.json`
and the runs of their CI workflow.

Usage: python3 monitor/monitor.py [--registry projects.toml] [--out .]

Writes `status.json` and `README.md`. Set GITHUB_TOKEN for the GitHub API
(Actions runs and commit dates); without it those checks report "unknown".
"""

import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
import tomllib
import urllib.error
import urllib.request

DEFAULT_BRANCHES = ["main", "nightly-testing"]
DEFAULT_WORKFLOW = "cd-pipeline.yml"
RANK = {"ok": 0, "unknown": 1, "warn": 2, "fail": 3}

# How the expected toolchain of a branch is found. A project picks one per
# branch in `projects.toml`; by default `main` follows Batteries `main` when the
# project requires Batteries and the newest Lean release otherwise, and
# `nightly-testing` follows downstream-lean4 `green` when the project requires
# Batteries and the newest Lean nightly otherwise.
POLICIES = {
    "release": "newest Lean release or release candidate",
    "stable": "newest Lean release, without release candidates",
    "nightly": "newest Lean nightly",
    "batteries": "toolchain of Batteries `main`",
    "downstream": "toolchain of downstream-lean4 `green`",
    "any": "no expectation",
}


# ---------------------------------------------------------------- fetching

def http(url, token=None):
    req = urllib.request.Request(url, headers={"User-Agent": "lean4-monitor"})
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.read().decode()
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise


def raw(repo, ref, path):
    return http(f"https://raw.githubusercontent.com/{repo}/{ref}/{path}")


def api(path, token):
    """GitHub REST call; returns None when it can't be made or answered."""
    try:
        text = http(f"https://api.github.com/{path}", token)
    except (urllib.error.URLError, OSError):
        return None
    return json.loads(text) if text else None


_refs = {}


def refs(repo):
    """All branch heads and tags of a repo, via `git ls-remote` (no token)."""
    if repo not in _refs:
        out = subprocess.run(["git", "ls-remote", "--heads", "--tags",
                              f"https://github.com/{repo}"],
                             capture_output=True, text=True, check=True).stdout
        table = {}
        for line in out.splitlines():
            sha, ref = line.split("\t")
            if ref.endswith("^{}"):  # peeled annotated tag wins
                table[ref[:-3]] = sha
            else:
                table.setdefault(ref, sha)
        _refs[repo] = table
    return _refs[repo]


def head(repo, name):
    """Resolve a branch or tag name to its commit, or None."""
    t = refs(repo)
    return t.get(f"refs/heads/{name}") or t.get(f"refs/tags/{name}")


def is_branch(repo, name):
    return f"refs/heads/{name}" in refs(repo)


def tags(repo):
    return [r.removeprefix("refs/tags/") for r in refs(repo) if r.startswith("refs/tags/")]


VERSION = re.compile(r"v(\d+)\.(\d+)\.(\d+)(?:-rc(\d+))?")


def version_key(tag):
    """Sort key for `vX.Y.Z` and `vX.Y.Z-rcN` tags, or None for other tags."""
    m = VERSION.fullmatch(tag)
    if not m:
        return None
    x, y, z, rc = m.groups()
    # A release sorts after all of its release candidates.
    return (int(x), int(y), int(z), int(rc) if rc else float("inf"))


def newest_version(repo, stable=False, major=None):
    vs = [t for t in tags(repo) if version_key(t)
          and not (stable and "-rc" in t)
          and (major is None or version_key(t)[0] == major)]
    return max(vs, key=version_key, default=None)


def repo_of(url):
    url = url.removesuffix(".git").rstrip("/")
    prefix = "https://github.com/"
    return url[len(prefix):] if url.startswith(prefix) else None


def now():
    return dt.datetime.now(dt.timezone.utc)


def parse_time(s):
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


def missing_since(repo, rev, ref, token):
    """When `ref` first moved past `rev`, or None if unknown.

    This is the date of the oldest commit that `rev` lacks on the first-parent
    path from the head of `ref`. Commits brought in by a merge (such as a merge
    of `main` into `nightly-testing`) keep their own older dates, so the oldest
    missing commit overall would overstate how long `rev` has been behind.
    """
    cmp = api(f"repos/{repo}/compare/{rev}...{ref}", token)
    if not cmp or not cmp.get("commits"):
        return None
    commits = cmp["commits"]
    if cmp.get("total_commits", len(commits)) > len(commits):
        # truncated list: the head is missing, so fall back to the oldest
        return parse_time(commits[0]["commit"]["committer"]["date"])
    by_sha = {c["sha"]: c for c in commits}
    c = commits[-1]
    while c["parents"] and c["parents"][0]["sha"] in by_sha:
        c = by_sha[c["parents"][0]["sha"]]
    return parse_time(c["commit"]["committer"]["date"])


# ---------------------------------------------------------------- collecting

def reference_toolchains(ref):
    """The toolchain each policy expects right now."""
    lean, nightly = ref["lean"], ref["lean_nightly"]
    bat, ds, ds_ref = ref["batteries"], ref["downstream"], ref["downstream_ref"]

    def prefixed(repo, tag):
        return f"{repo}:{tag}" if tag else None

    nightlies = sorted(t for t in tags(nightly) if t.startswith("nightly-"))
    return {
        "release": prefixed(lean, newest_version(lean)),
        "stable": prefixed(lean, newest_version(lean, stable=True)),
        "nightly": prefixed(lean, nightlies[-1] if nightlies else None),
        "batteries": (raw(bat, "main", "lean-toolchain") or "").strip() or None,
        "downstream": (raw(ds, ds_ref, "lean-toolchain") or "").strip() or None,
        "any": None,
    }


def collect_branch(project, branch, token):
    repo = project["repo"]
    workflow = project.get("workflow", DEFAULT_WORKFLOW)
    base = {"repo": repo, "branch": branch, "workflow": workflow}
    sha = head(repo, branch)
    if sha is None:
        return {**base, "exists": False}
    toolchain = (raw(repo, sha, "lean-toolchain") or "").strip() or None
    manifest = raw(repo, sha, "lake-manifest.json")
    packages = []
    if manifest:
        for p in json.loads(manifest).get("packages", []):
            if p.get("type") == "git":
                packages.append({k: p.get(k) for k in
                                 ("name", "url", "rev", "inputRev", "subDir")})
    run = None
    runs = api(f"repos/{repo}/actions/workflows/{workflow}/runs"
               f"?branch={branch}&event=push&per_page=1", token)
    if runs and runs.get("workflow_runs"):
        r = runs["workflow_runs"][0]
        run = {k: r.get(k) for k in
               ("head_sha", "status", "conclusion", "html_url", "updated_at")}
    return {**base, "exists": True, "sha": sha, "toolchain": toolchain,
            "packages": packages, "run": run}


def policy(project, branch, packages):
    explicit = project.get("toolchain", {})
    if branch in explicit:
        return explicit[branch]
    # On `nightly-testing`, Batteries comes from downstream-lean4.
    uses_batteries = any(p["name"] == "batteries" for p in packages)
    if branch == "nightly-testing":
        return "downstream" if uses_batteries else "nightly"
    return "batteries" if uses_batteries else "release"


def collect(reg, token):
    references = reference_toolchains(reg["reference"])
    projects = []
    for p in reg["project"]:
        for b in p.get("branches", DEFAULT_BRANCHES):
            c = collect_branch(p, b, token)
            c["policy"] = policy(p, b, c.get("packages", []))
            c["expected_toolchain"] = references[c["policy"]]
            projects.append(c)
    return {"time": now().isoformat(timespec="seconds"),
            "references": references, "projects": projects}


# ---------------------------------------------------------------- checking

def finding(level, check, msg, **extra):
    return {"level": level, "check": check, "msg": msg, **extra}


def check_project(c, thresholds, token, own_repos):
    """Per-branch checks: build status, toolchain, pins. Returns findings."""
    out = []
    if not c["exists"]:
        return [finding("fail", "branch", f"no `{c['branch']}` branch")]

    run = c["run"]
    if run is None:
        out.append(finding("unknown", "ci", f"no `{c['workflow']}` run found"))
    elif run["head_sha"] != c["sha"]:
        out.append(finding("warn", "ci", "head not built yet", url=run["html_url"]))
    elif run["status"] != "completed":
        out.append(finding("unknown", "ci", "build running", url=run["html_url"]))
    elif run["conclusion"] != "success":
        out.append(finding("fail", "ci", f"build {run['conclusion']}", url=run["html_url"]))

    want = c["expected_toolchain"]
    if want and c["toolchain"] != want:
        out.append(finding(toolchain_level(c["toolchain"], want, thresholds),
                           "toolchain", f"toolchain `{c['toolchain']}`, expected `{want}`"))

    for p in c["packages"]:
        dep = repo_of(p["url"])
        ref = p["inputRev"]
        if dep is None or not ref:
            continue
        kind = "own pin" if dep in own_repos else "pin"
        if not is_branch(dep, ref):
            # Pinned to a tag: say so when the same major version has a newer release.
            k = version_key(ref)
            if k and head(dep, ref):
                newer = newest_version(dep, stable="-rc" not in ref, major=k[0])
                if newer and version_key(newer) > k:
                    out.append(finding("warn", kind,
                                       f"{p['name']} at `{ref}`, `{dep}` has `{newer}`"))
            continue
        tip = head(dep, ref)
        if p["rev"] == tip:
            continue
        since = missing_since(dep, p["rev"], ref, token)
        msg = f"{p['name']} at `{p['rev'][:7]}`, `{dep}@{ref}` is `{tip[:7]}`"
        if since is None:
            out.append(finding("unknown", kind, msg))
        else:
            days = (now() - since).total_seconds() / 86400
            level = ("fail" if days > thresholds["behind_fail_days"] else
                     "warn" if days > thresholds["behind_warn_days"] else "ok")
            out.append(finding(level, kind, f"{msg} (behind {days:.1f} days)"))
    return out


def nightly_date(toolchain):
    try:
        return dt.date.fromisoformat(toolchain.rsplit("nightly-", 1)[1])
    except (AttributeError, IndexError, ValueError):
        return None


def toolchain_level(have, want, thresholds):
    """Nightlies a few days old only warn; any other mismatch fails."""
    a, b = nightly_date(have), nightly_date(want)
    if a and b and (b - a).days <= thresholds["behind_fail_days"]:
        return "warn"
    return "fail"


def key(p):
    return (repo_of(p["url"]) or p["url"], p["subDir"] or "", p["inputRev"] or "")


def check_together(projects):
    """Cross-project check on one branch: shared packages should agree.

    Only projects that require a package at the same branch or tag are
    compared, since a pin to a release tag is meant to differ from `main`.
    """
    out = []
    revs = {}
    for c in projects:
        if c["exists"]:
            for p in c["packages"]:
                revs.setdefault(key(p), {}).setdefault(p["rev"], []).append(c["repo"])
    for (repo, sub, ref), by in sorted(revs.items()):
        if len(by) > 1:
            name = repo + (f"/{sub}" if sub else "") + (f"@{ref}" if ref else "")
            out.append(finding("warn", "shared package",
                               f"projects pin {name} at {len(by)} different revs",
                               groups={r[:7]: v for r, v in by.items()}))
    return out


def worst(findings):
    return max((f["level"] for f in findings), key=RANK.get, default="ok")


def check(data, reg, token):
    own_repos = {p["repo"] for p in reg["project"]}
    for c in data["projects"]:
        c["findings"] = check_project(c, reg["thresholds"], token, own_repos)
        c["status"] = worst(c["findings"])
    together = {}
    for b in sorted({c["branch"] for c in data["projects"]}):
        fs = check_together([c for c in data["projects"] if c["branch"] == b])
        together[b] = {"status": worst(fs), "findings": fs}
    data["together"] = together
    data["status"] = worst([{"level": c["status"]} for c in data["projects"]] +
                           [{"level": t["status"]} for t in together.values()])
    return data


# ---------------------------------------------------------------- reporting

ICON = {"ok": "✅", "warn": "⚠️", "fail": "❌", "unknown": "❔"}


def short(toolchain):
    return (toolchain or "?").removeprefix("leanprover/lean4:")


def report(data):
    lines = ["# Lean project monitor", "",
             "Checks that the Lean projects listed in [`projects.toml`](projects.toml) "
             "are on a current toolchain, without building them: it reads each "
             "project's `lean-toolchain`, `lake-manifest.json` and CI runs. On each "
             "branch, every project should be on its expected toolchain, be green at "
             "its head and pin every dependency at the current head of the branch it "
             "tracks. A dependency pinned to a release tag should be on the newest "
             "release of that major version. Projects on the same branch should agree "
             "on the revision of every shared package.", "",
             f"{ICON[data['status']]} Last change {data['time']}. "
             "This file is generated by `monitor/monitor.py`; "
             "[`status.json`](status.json) has the raw data.", "",
             "Expected toolchains:", ""]
    for name, tc in data["references"].items():
        if name != "any":
            lines.append(f"- {name} ({POLICIES[name]}): `{short(tc)}`")
    lines.append("")
    for b, t in data["together"].items():
        rows = [c for c in data["projects"] if c["branch"] == b]
        lines += [f"## `{b}`", "", f"Together: {ICON[t['status']]}", "",
                  "| Project | Status | Commit | Toolchain | Expected | CI |",
                  "|---|---|---|---|---|---|"]
        for c in rows:
            url = f"https://github.com/{c['repo']}"
            if not c["exists"]:
                lines.append(f"| [{c['repo']}]({url}) | {ICON[c['status']]} | | | | |")
                continue
            run = c["run"]
            ci = f"[{run['conclusion'] or run['status']}]({run['html_url']})" if run else "?"
            lines.append(f"| [{c['repo']}]({url}/tree/{b}) | {ICON[c['status']]} | "
                         f"[`{c['sha'][:7]}`]({url}/commit/{c['sha']}) | "
                         f"`{short(c['toolchain'])}` | {c['policy']} | {ci} |")
        lines.append("")
        problems = [(c["repo"], f) for c in rows for f in c["findings"]
                    if f["level"] != "ok"]
        problems += [("all projects", f) for f in t["findings"]]
        if problems:
            lines += ["Problems:", ""]
            for who, f in problems:
                lines.append(f"- {ICON[f['level']]} **{who}** ({f['check']}): {f['msg']}")
                for k, v in f.get("groups", {}).items():
                    lines.append(f"  - `{k}`: {', '.join(v)}")
            lines.append("")
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--registry", default="projects.toml")
    ap.add_argument("--out", default=".")
    args = ap.parse_args()
    with open(args.registry, "rb") as f:
        reg = tomllib.load(f)
    token = os.environ.get("GITHUB_TOKEN")
    data = check(collect(reg, token), reg, token)
    path = os.path.join(args.out, "status.json")
    if os.path.exists(path):
        with open(path) as f:
            old = json.load(f)
        if {**old, "time": None} == {**data, "time": None}:
            data["time"] = old["time"]  # keep the files identical
    with open(path, "w") as f:
        json.dump(data, f, indent=1, sort_keys=True)
        f.write("\n")
    with open(os.path.join(args.out, "README.md"), "w") as f:
        f.write(report(data))
    print(f"overall: {data['status']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
