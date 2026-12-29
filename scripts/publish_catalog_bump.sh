#!/usr/bin/env bash
# Open, refresh, replace or close the pull request of one catalog bump group.
# catalog-bump.yml runs this once per group that `catalog_bump.py update --groups-dir` wrote.
# Needs BUMP_BRANCH, GROUP_DIR, APP_SLUG, REPO_FULL_NAME and GH_TOKEN.
# CATALOG and SOURCES name the package's manifest and its tracking file.
set -euo pipefail
CATALOG="${CATALOG:-catalog/apm.yml}"
SOURCES="${SOURCES:-catalog-sources.toml}"

cp "${GROUP_DIR}/apm.yml" "${CATALOG}"
python3 scripts/catalog_bump.py check --apm-file "${CATALOG}" --sources-file "${SOURCES}"

open_prs_json="$(gh pr list --head "${BUMP_BRANCH}" --state open --limit 100 --json number,isCrossRepository,baseRefName,author)"
pr_info="$(printf '%s' "${open_prs_json}" | python3 -c '
import json, sys
slug = sys.argv[1]
bot_logins = {f"app/{slug}", f"{slug}[bot]"}
same_repo = [p for p in json.load(sys.stdin) if p.get("isCrossRepository") is False]
foreign = [
    p for p in same_repo
    if not (
        (p.get("author") or {}).get("is_bot") is True
        and (p.get("author") or {}).get("login") in bot_logins
        and p.get("baseRefName") == "main"
    )
]
if foreign:
    nums = ", ".join(str(p.get("number")) for p in foreign)
    print(f"FOREIGN:{nums}")
elif len(same_repo) > 1:
    nums = ", ".join(str(p.get("number")) for p in same_repo)
    print(f"FOREIGN:multiple:{nums}")
elif same_repo:
    num = same_repo[0].get("number")
    print(f"BOT:{num}")
else:
    print("NONE")
' "${APP_SLUG}")"
case "${pr_info}" in
  FOREIGN:*)
    echo "Refusing to touch ${BUMP_BRANCH}: non-bot or unexpected open PR(s) exist (${pr_info#FOREIGN:})." >&2
    exit 1
    ;;
  BOT:*) pr="${pr_info#BOT:}" ;;
  NONE) pr="" ;;
  *)
    echo "Unexpected PR classification: ${pr_info}" >&2
    exit 1
    ;;
esac

if git diff --quiet -- "${CATALOG}" && [[ -z "${pr}" ]]; then
  echo "Catalog pins unchanged."
  exit 0
fi

gh auth setup-git

verify_bot_owned_tip() {
  local oid="$1"
  local merge_base
  merge_base="$(git merge-base HEAD "${oid}")"
  local local_changed
  local_changed="$(git diff --name-only "${merge_base}..${oid}")"
  if [[ "${local_changed}" != "${CATALOG}" ]]; then
    echo "Refusing to touch ${BUMP_BRANCH}: diff ${merge_base}..${oid} touches files other than ${CATALOG}." >&2
    return 1
  fi
  local compare_json
  compare_json="$(gh api "/repos/${REPO_FULL_NAME}/compare/main...${oid}")"
  local is_bot_only
  is_bot_only="$(printf '%s' "${compare_json}" | python3 -c '
import json, sys
slug, oid, catalog = sys.argv[1:4]
d = json.load(sys.stdin)
ahead_by = d.get("ahead_by")
commits = d.get("commits") or []
if not isinstance(ahead_by, int) or ahead_by < 1 or len(commits) != ahead_by:
    print("false")
    raise SystemExit(0)
if commits[-1].get("sha") != oid:
    print("false")
    raise SystemExit(0)
files = [f.get("filename") for f in (d.get("files") or [])]
if files != [catalog]:
    print("false")
    raise SystemExit(0)
author_logins = {f"{slug}[bot]", f"app/{slug}"}
committer_logins = {"web-flow", f"{slug}[bot]", f"app/{slug}"}
for c in commits:
    parents = c.get("parents") or []
    author = c.get("author") or {}
    committer = c.get("committer") or {}
    commit_meta = c.get("commit") or {}
    ver = commit_meta.get("verification") or {}
    if (
        len(parents) != 1
        or ver.get("verified") is not True
        or ver.get("reason") != "valid"
        or author.get("type") != "Bot"
        or author.get("login") not in author_logins
        or committer.get("login") not in committer_logins
    ):
        print("false")
        raise SystemExit(0)
print("true")
' "${APP_SLUG}" "${oid}" "${CATALOG}")"
  if [[ "${is_bot_only}" != "true" ]]; then
    echo "Refusing to touch ${BUMP_BRANCH}: tip ${oid} lacks verified GitHub-signed bot-only provenance." >&2
    return 1
  fi
}

create_signed_commit() {
  local expected_oid="$1"
  local headline="$2"
  local new_oid
  new_oid="$(python3 -c '
import base64, json, sys
repo, branch, expected_oid, headline, catalog = sys.argv[1:6]
with open(catalog, "rb") as fh:
    b64 = base64.b64encode(fh.read()).decode("ascii")
query = (
    "mutation($input: CreateCommitOnBranchInput!) { "
    "createCommitOnBranch(input: $input) { commit { oid } } }"
)
payload = {
    "query": query,
    "variables": {
        "input": {
            "branch": {"repositoryNameWithOwner": repo, "branchName": branch},
            "expectedHeadOid": expected_oid,
            "message": {"headline": headline},
            "fileChanges": {"additions": [{"path": catalog, "contents": b64}]},
        }
    },
}
print(json.dumps(payload))
' "${REPO_FULL_NAME}" "${BUMP_BRANCH}" "${expected_oid}" "${headline}" "${CATALOG}" | \
    gh api graphql --input - --jq '.data.createCommitOnBranch.commit.oid')"
  if [[ ! "${new_oid}" =~ ^[0-9a-f]{40}$ ]]; then
    echo "createCommitOnBranch returned invalid commit SHA: ${new_oid}" >&2
    return 1
  fi
  printf '%s\n' "${new_oid}"
}

# Call this only after verify_bot_owned_tip accepted ${remote_oid}. The lease refuses if the branch moved since.
remove_bump_branch() {
  local close_note="$1"
  git push --force-with-lease="refs/heads/${BUMP_BRANCH}:${remote_oid}" origin ":refs/heads/${BUMP_BRANCH}"
  if [[ -z "${pr}" ]]; then
    return 0
  fi
  local pr_state
  pr_state="$(gh pr view "${pr}" --json state --jq .state)"
  case "${pr_state}" in
    OPEN) gh pr close "${pr}" --comment "${close_note}" ;;
    CLOSED) gh pr comment "${pr}" --body "${close_note}" ;;
    MERGED) echo "PR #${pr} was already merged; leaving without comment." ;;
    *) echo "PR #${pr} in unexpected state ${pr_state}; leaving without comment." ;;
  esac
}

if git diff --quiet -- "${CATALOG}"; then
  close_note="Nothing left to bump here: main matches upstream, or the change moved to another bump pull request."
  echo "Catalog pins unchanged."
  git fetch origin "refs/heads/${BUMP_BRANCH}:refs/remotes/origin/${BUMP_BRANCH}"
  remote_oid="$(git rev-parse "refs/remotes/origin/${BUMP_BRANCH}")"
  if ! verify_bot_owned_tip "${remote_oid}"; then
    echo "Refusing to close ${BUMP_BRANCH} PR #${pr}: branch tip lacks verified bot-only provenance." >&2
    exit 1
  fi
  remove_bump_branch "${close_note}"
  exit 0
fi

title="$(cat "${GROUP_DIR}/title")"
auto_merge="$(cat "${GROUP_DIR}/auto-merge")"
{
  echo "Automated bump of pinned catalog plugins in \`${CATALOG}\`."
  echo
  cat "${GROUP_DIR}/summary.md"
} > "${GROUP_DIR}/body.md"
cat "${GROUP_DIR}/body.md" >> "${GITHUB_STEP_SUMMARY:-/dev/null}"

has_remote=false
remote_oid=""
if [[ -n "${pr}" ]]; then
  git fetch origin "refs/heads/${BUMP_BRANCH}:refs/remotes/origin/${BUMP_BRANCH}"
  remote_oid="$(git rev-parse "refs/remotes/origin/${BUMP_BRANCH}")"
  verify_bot_owned_tip "${remote_oid}"
  has_remote=true
else
  existing_ref="$(git ls-remote --heads origin "refs/heads/${BUMP_BRANCH}")"
  if [[ -n "${existing_ref}" ]]; then
    git fetch origin "refs/heads/${BUMP_BRANCH}:refs/remotes/origin/${BUMP_BRANCH}"
    remote_oid="$(git rev-parse "refs/remotes/origin/${BUMP_BRANCH}")"
    if ! verify_bot_owned_tip "${remote_oid}"; then
      echo "Refusing to overwrite existing remote branch ${BUMP_BRANCH} without verified bot-only provenance." >&2
      exit 1
    fi
    echo "Recovering orphaned bot-owned branch ${BUMP_BRANCH} (${remote_oid})."
    has_remote=true
  fi
fi

if [[ -n "${pr}" && "${auto_merge}" != "true" ]]; then
  # Turn auto-merge off before pushing; abort if disabling fails or state is unexpected.
  auto_enabled="$(gh pr view "${pr}" --json autoMergeRequest --jq '.autoMergeRequest != null')"
  case "${auto_enabled}" in
    true) gh pr merge "${pr}" --disable-auto ;;
    false) ;;
    *)
      echo "Unexpected autoMergeRequest state: ${auto_enabled}" >&2
      exit 1
      ;;
  esac
fi

if [[ "${has_remote}" == "true" ]]; then
  # Apply only this group's bump to the commit where the branch started. Copying
  # newer pins of other plugins from main would conflict once those move again.
  merge_base="$(git merge-base HEAD "${remote_oid}")"
  git show "${merge_base}:${CATALOG}" > "${GROUP_DIR}/branch-base.yml"
  git show "HEAD:${CATALOG}" > "${GROUP_DIR}/main.yml"
  conflicts=0
  git merge-file -p "${GROUP_DIR}/branch-base.yml" "${GROUP_DIR}/main.yml" "${GROUP_DIR}/apm.yml" \
    > "${GROUP_DIR}/branch.yml" || conflicts=$?
  if [[ "${conflicts}" -gt 127 ]]; then
    echo "::error::${BUMP_BRANCH}: git merge-file failed (${conflicts})." >&2
    exit 1
  fi
  if [[ "${conflicts}" -gt 0 ]]; then
    # Main changed the same pin, so the branch would conflict. Start again from main.
    echo "Replacing ${BUMP_BRANCH} (${remote_oid}): main changed the same pin since it started."
    remove_bump_branch "Main changed the same pin since this branch started. The same job opens a new pull request from the current main."
    if [[ -n "${pr}" ]]; then
      printf '\nReplaces #%s, which no longer merged into main.\n' "${pr}" >> "${GROUP_DIR}/body.md"
    fi
    pr=""
    has_remote=false
  fi
fi

committed=true
if [[ "${has_remote}" == "true" ]]; then
  cp "${GROUP_DIR}/branch.yml" "${CATALOG}"
  if git show "refs/remotes/origin/${BUMP_BRANCH}:${CATALOG}" | cmp -s - "${CATALOG}"; then
    expected_head="${remote_oid}"
    echo "Remote ${BUMP_BRANCH} ${CATALOG} already matches; skipping commit."
    committed=false
  else
    expected_head="$(create_signed_commit "${remote_oid}" "${title}")"
  fi
else
  base_sha="$(git rev-parse HEAD)"
  gh api --method POST "/repos/${REPO_FULL_NAME}/git/refs" \
    -f "ref=refs/heads/${BUMP_BRANCH}" -f "sha=${base_sha}" >/dev/null
  if ! expected_head="$(create_signed_commit "${base_sha}" "${title}")"; then
    git push --force-with-lease="refs/heads/${BUMP_BRANCH}:${base_sha}" origin ":refs/heads/${BUMP_BRANCH}" || true
    exit 1
  fi
fi

# A pull request that waits for a yes carries the label that the issue watch reads.
# Without a new commit it stays as people left it.
# The `${x[@]+...}` form is for the bash 3.2 of macOS: there `set -u` rejects an empty array.
edit_label=()
create_label=()
if [[ "${auto_merge}" != "true" ]]; then
  create_label=(--label ready-for-agent)
  if [[ "${committed}" == "true" ]]; then
    edit_label=(--add-label ready-for-agent)
  fi
fi
if [[ -n "${pr}" ]]; then
  gh pr edit "${pr}" --title "${title}" --body-file "${GROUP_DIR}/body.md" ${edit_label[@]+"${edit_label[@]}"}
else
  gh pr create --head "${BUMP_BRANCH}" --base main \
    --title "${title}" --body-file "${GROUP_DIR}/body.md" ${create_label[@]+"${create_label[@]}"}
fi
# Only changes that pass the fail-closed diff guard merge automatically.
if [[ "${auto_merge}" == "true" ]]; then
  merge_target="${pr:-${BUMP_BRANCH}}"
  gh pr merge "${merge_target}" --auto --squash --match-head-commit "${expected_head}"
fi
