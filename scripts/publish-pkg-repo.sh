#!/bin/sh
# publish-pkg-repo.sh — verify and publish immutable package inputs with guarded
# local commits. Tagged staging/discard touch catalogue paths only; tagged
# promotion and Nightly render the site in the same atomic final commit.
#
# PUBLISH_KIND selects the mode (default "tagged" when unset):
#   tagged   PFB_SRC/scripts/publish_release.py verifies + assembles a tagged
#            Release's assets against the pinned ROUTE matrix.
#   nightly  PFB_SRC/scripts/publish_nightly.py verifies + assembles a verified
#            Nightly handoff's assets, fanned out to <varver>/<arch> for every
#            ROUTE varver sharing each build's runtime tuple.
# Neither publisher ever runs git itself; this script owns the ONLY git mutation
# in the whole flow: syncing PKG_REPO to origin/main, staging exactly what the
# publisher reports touched, committing, and pushing.
#
# CONTAINMENT: a publisher failure — verification, or a mid-regeneration
# write-back fault inside catalogue_assembly.py — must never reach a commit. This
# script enforces that structurally: every git mutation (add/commit/push) happens
# strictly AFTER a successful publisher run, and a non-zero exit from it
# is `exit 1` on the spot, before any git add ever runs. There is no
# `git add -A` / `git add .` anywhere below — only the exact touched (channel,
# varver) directories the publisher reports. A second, independent guard runs
# right before every commit (every mode): the staged diff must touch ONLY
# docs/<stable|testing|edge|nightly|staging>/ paths — catches a hostile or buggy
# "updated <path>" report (e.g. a `..`-bearing target) that the per-target `git
# add` alone would otherwise trust blindly.
#
# On a rejected push (another run advanced origin/main first), the ENTIRE cycle
# reruns from a fresh sync — not a rebase of the local commit — because
# the publisher's retention must see the racing run's tree, not stale local
# state. checkout -B restores tracked files; `git clean -fdx -- docs` drops
# untracked and ignored publication leftovers under docs/ so residue from the
# rejected local commit cannot make the fresh publisher falsely report NOOP.
#
# PUBLISH_STAGE additionally selects WHEN a tagged catalogue commit becomes the
# live Pages site (issue #2389 — gate-before-announce). docs/ on `main` IS the
# Pages site, so a plain publish (PUBLISH_STAGE=direct, the default) commits the
# catalogue directly. The three extra values split that into a stage-then-promote
# flow:
#   stage    run the publisher exactly as "direct" does, against the real tree,
#            then relocate its output under docs/staging/<run-segment>/ instead
#            of leaving it at its real (channel, varver) location — restoring
#            the original bytes there — so a live install can be gated against
#            the staged path while nothing else on the site moves. A catalogue
#            no-op stages nothing and reports GITHUB_OUTPUT noop=true.
#   promote  move a previously staged tree (STAGING_PREFIX) into its real
#            location — this is the step that actually goes live. Never runs
#            the publisher.
#   discard  drop a previously staged tree (STAGING_PREFIX) without ever going
#            live. Never runs the publisher.
# promote/discard act on STAGING_PREFIX as staged (a prior "stage" run's own
# GITHUB_OUTPUT staging_prefix). PUBLISH_STAGE values other than "direct" are a
# usage error under PUBLISH_KIND=nightly — nightly keeps today's
# publish-then-gate flow untouched.
#
# Required environment — every mode:
#   PFB_SRC               current pkg checkout containing the local publisher/site code
#   PKG_REPO              same pkg checkout with a credentialed origin remote
#   SOURCE_RUN_ID          identifies this run to the publisher (tagged:
#                        publish_release.py intake; nightly: must equal the
#                        handoff's own run_id — see publish_nightly.py --help).
#                        PUBLISH_STAGE=stage also uses it as a staging path
#                        segment: `:` is translated to `-` (the real workflows
#                        set SOURCE_RUN_ID="<run_id>:<run_attempt>"), and it must
#                        otherwise match [0-9A-Za-z_:-]+.
# Optional — every mode:
#   PUBLISH_KIND           "tagged" (default) or "nightly"; anything else is a
#                        usage error
#   PUBLISH_STAGE           "direct" (default), "stage", "promote", or "discard";
#                        anything else is a usage error. Only "direct" is valid
#                        when PUBLISH_KIND=nightly.
#   MAX_PUSH_ATTEMPTS      bounded retry count (default 5)
#   PFB_SIGN_KEY           path to an ECDSA private key (PEM); when set and
#                        non-empty, passed to the publisher as --sign-key so the
#                        catalogue it (re)generates is signed (issue #2675).
#                        Unset or empty = unsigned, exactly today's behaviour.
#                        Because ECDSA signing is randomised, a target whose
#                        only reported changes are its catalogue archives
#                        (packagesite.pkg/data.pkg) — and whose archives, per
#                        scripts/catalogue_sig_only.py, differ from HEAD only in
#                        `.sig` members — is restored and dropped as a NOOP
#                        instead of publishing a re-signature of nothing.
# Optional — PUBLISH_STAGE=stage only, when GITHUB_ACTIONS-style outputs are
# wanted:
#   GITHUB_OUTPUT           when set and non-empty, this run appends
#                        staging_prefix=staging/<segment>,
#                        touched=<compact JSON array of "channel/varver">, and
#                        noop=true|false.
#
# Required environment — PUBLISH_KIND=tagged, PUBLISH_STAGE=direct|stage only:
#   SOURCE_REPOSITORY, RELEASE_ID, RELEASE_TAG, SOURCE_SHA, DESTINATIONS
#                        the rest of the publish_release.py intake — see its --help
#   ASSETS_DIR             directory of downloaded .pkg assets + digests.json sidecar
#   HANDOFF_FILE           durable build-time tagged release handoff JSON; required
#                        unless COMPATIBILITY_ROUTE_MATRIX is set
#   COMPATIBILITY_ROUTE_MATRIX
#                        pkg-owned ROUTE matrix for immutable Releases published
#                        before handoffs existed; satisfies the HANDOFF_FILE requirement
#
# Optional — PUBLISH_KIND=tagged, PUBLISH_STAGE=direct|stage only:
#   RELEASE_NOTES_FILE     the Release body (Markdown); when set and non-empty, passed
#                        to publish_release.py as --notes-file so each touched
#                        catalogue gets a notes.json (pfBlockerNG/pfBlockerNG#3816).
#                        Unset or empty = no notes.json.
#
# Required environment — PUBLISH_KIND=tagged, PUBLISH_STAGE=promote only:
#   RELEASE_TAG, DESTINATIONS  commit trailers
#   ROUTE_MATRIX          exact matrix stored by the corresponding stage
#
# Required environment — PUBLISH_KIND=tagged, PUBLISH_STAGE=discard only:
#   (none beyond the unconditional PFB_SRC/PKG_REPO/SOURCE_RUN_ID above) —
#   discard only removes a staged tree and commits the removal; it never runs
#   the publisher.
#
# Required environment — PUBLISH_KIND=nightly only:
#   HANDOFF_FILE          exact Nightly handoff JSON
#   RESULTS_DIR           downloaded nightly-result-<major>-php<php>-<py>-<arch>/ legs
#   NIGHTLY_ARTIFACT_REF  exact digest reference recorded in the commit receipt
#
# Required environment — PUBLISH_STAGE=promote|discard only:
#   STAGING_PREFIX          "staging/<segment>", as emitted by a prior "stage"
#                        run's GITHUB_OUTPUT staging_prefix — must match
#                        staging/[0-9A-Za-z_-]+

set -eu

PUBLISH_KIND="${PUBLISH_KIND:-tagged}"
case "$PUBLISH_KIND" in
    tagged | nightly) ;;
    *)
        echo "::error::PUBLISH_KIND must be 'tagged' or 'nightly', got '${PUBLISH_KIND}'" >&2
        exit 1
        ;;
esac

PUBLISH_STAGE="${PUBLISH_STAGE:-direct}"
case "$PUBLISH_STAGE" in
    direct | stage | promote | discard) ;;
    *)
        echo "::error::PUBLISH_STAGE must be 'direct', 'stage', 'promote', or 'discard', got '${PUBLISH_STAGE}'" >&2
        exit 1
        ;;
esac

: "${PFB_SRC:?PFB_SRC is required}"
: "${PKG_REPO:?PKG_REPO is required}"
: "${SOURCE_RUN_ID:?SOURCE_RUN_ID is required}"

case "$PUBLISH_KIND" in
    tagged)
        # Required-var set depends on PUBLISH_STAGE: direct/stage run the publisher
        # (needs the full publish_release.py intake); promote only writes a commit
        # + its own trailers (needs a strict subset); discard needs nothing here at
        # all (issue #2389) — the workflow's promote-pkg-repo job never exports
        # ASSETS_DIR, so requiring it unconditionally broke every promote/discard;
        # only what each mode reads is required.
        case "$PUBLISH_STAGE" in
            direct | stage)
                : "${SOURCE_REPOSITORY:?SOURCE_REPOSITORY is required}"
                : "${RELEASE_ID:?RELEASE_ID is required}"
                : "${RELEASE_TAG:?RELEASE_TAG is required}"
                : "${SOURCE_SHA:?SOURCE_SHA is required}"
                : "${DESTINATIONS:?DESTINATIONS is required}"
                : "${ASSETS_DIR:?ASSETS_DIR is required}"
                if [ -z "${HANDOFF_FILE:-}" ] && [ -z "${COMPATIBILITY_ROUTE_MATRIX:-}" ]; then
                    : "${HANDOFF_FILE:?HANDOFF_FILE is required when no compatibility route matrix is provided}"
                fi
                ;;
            promote)
                : "${RELEASE_TAG:?RELEASE_TAG is required}"
                : "${DESTINATIONS:?DESTINATIONS is required}"
                ;;
            discard) ;;
        esac
        ;;
    nightly)
        : "${HANDOFF_FILE:?HANDOFF_FILE is required}"
        : "${RESULTS_DIR:?RESULTS_DIR is required}"
        : "${NIGHTLY_ARTIFACT_REF:?NIGHTLY_ARTIFACT_REF is required}"
        ;;
esac

if [ "$PUBLISH_STAGE" = stage ]; then
    : "${ROUTE_MATRIX:?ROUTE_MATRIX is required for tagged staging}"
fi

# nightly keeps today's publish-then-gate flow untouched — staging a Nightly
# snapshot is out of scope here (see the header docblock).
if [ "$PUBLISH_KIND" = nightly ] && [ "$PUBLISH_STAGE" != direct ]; then
    echo "::error::PUBLISH_STAGE must be 'direct' when PUBLISH_KIND=nightly, got '${PUBLISH_STAGE}'" >&2
    exit 1
fi

# --- PUBLISH_STAGE=stage: derive the staging path segment ------------------
# The real workflows set SOURCE_RUN_ID="<run_id>:<run_attempt>" (a colon), but a
# staging path is a single filesystem/git path segment — `:` is translated to
# `-` up front, and anything else outside [0-9A-Za-z_:-] (space, `/`, `.` — which
# also rules out `..`) is rejected before any git call.
if [ "$PUBLISH_STAGE" = stage ]; then
    case "$SOURCE_RUN_ID" in
        '' | *[!0-9A-Za-z_:-]*)
            echo "::error::SOURCE_RUN_ID must match [0-9A-Za-z_:-]+ when PUBLISH_STAGE=stage (used as a staging path segment), got '${SOURCE_RUN_ID}'" >&2
            exit 1
            ;;
    esac
    STAGING_SEGMENT=$(printf '%s' "$SOURCE_RUN_ID" | tr ':' '-')
    stage_prefix="staging/${STAGING_SEGMENT}"
fi

# --- PUBLISH_STAGE=promote|discard: validate the caller-supplied prefix ----
case "$PUBLISH_STAGE" in
    promote | discard)
        if [ -z "${STAGING_PREFIX:-}" ]; then
            echo "::error::STAGING_PREFIX is required when PUBLISH_STAGE=${PUBLISH_STAGE}" >&2
            exit 1
        fi
        case "$STAGING_PREFIX" in
            staging/*)
                staging_prefix_rest="${STAGING_PREFIX#staging/}"
                case "$staging_prefix_rest" in
                    '' | *[!0-9A-Za-z_-]*)
                        echo "::error::STAGING_PREFIX must match staging/[0-9A-Za-z_-]+, got '${STAGING_PREFIX}'" >&2
                        exit 1
                        ;;
                esac
                ;;
            *)
                echo "::error::STAGING_PREFIX must match staging/[0-9A-Za-z_-]+, got '${STAGING_PREFIX}'" >&2
                exit 1
                ;;
        esac
        ;;
esac

MAX_PUSH_ATTEMPTS="${MAX_PUSH_ATTEMPTS:-5}"
# A bound below 1 (or a non-numeric one) makes the retry loop body unreachable, so
# the script would report a push rejection for a push it never attempted.
case "$MAX_PUSH_ATTEMPTS" in
    '' | *[!0-9]*) MAX_PUSH_ATTEMPTS=0 ;;
esac
[ "$MAX_PUSH_ATTEMPTS" -ge 1 ] || {
    echo "::error::MAX_PUSH_ATTEMPTS must be a positive integer" >&2
    exit 1
}

export PFB_SRC

# Catalogue-owned top-level prefixes — MUST equal render-pkg-site.sh's own
# CATALOGUE_DIRS (the two scripts own disjoint, complementary halves of docs/).
CATALOGUE_DIRS="stable testing edge nightly staging"

PUBLISH_RENDER_SITE="${PUBLISH_RENDER_SITE:-0}"
case "$PUBLISH_RENDER_SITE" in
    0 | 1) ;;
    *) echo "::error::PUBLISH_RENDER_SITE must be 0 or 1" >&2; exit 1 ;;
esac
if [ "$PUBLISH_RENDER_SITE" = 1 ]; then
    : "${BASE_URL:?BASE_URL is required when PUBLISH_RENDER_SITE=1}"
    : "${ROUTE_MATRIX:?ROUTE_MATRIX is required when PUBLISH_RENDER_SITE=1}"
fi
rendered=0


# --- shell helpers (PUBLISH_STAGE stage/promote/discard, plus the
# catalogue-only guard shared by every mode) ---------------------------------

# Removes any docs/staging tree entirely — used both to sweep a stale tree left
# by an earlier crashed "stage" run (before laying down a fresh one) and, on
# "promote", to drop the whole staging area once its content has been moved out.
remove_docs_staging_tree() {
    [ -d "${PKG_REPO}/docs/staging" ] || return 0
    if git -C "$PKG_REPO" ls-files --error-unmatch docs/staging >/dev/null 2>&1; then
        git -C "$PKG_REPO" rm -r --quiet docs/staging
    fi
    rm -rf "${PKG_REPO}/docs/staging"
}

# Direct/nightly mode only: stage exactly docs/<target> for every $touched —
# never -A. A hostile or drifted "updated <target>" report reaching outside
# docs/<catalogue dir>/ is caught by assert_catalogue_only_staged below, not here.
stage_touched_targets() {
    for target in $touched; do
        git -C "$PKG_REPO" add -- "docs/${target}"
    done
}

# EVERY mode, called right after the publisher runs, before either downstream
# NOOP decision (the stage-only phantom filter directly below, and the
# direct/nightly `git add` + `git diff --cached --quiet` further down) can see
# $touched. ECDSA signatures are randomised (issue #2675): re-signing an
# UNCHANGED catalogue payload with the SAME key still rewrites every `.sig`
# member, so a byte-for-byte republish would otherwise look like a real
# change. A target qualifies only when git reports EXACTLY its catalogue
# archives (packagesite.pkg/data.pkg) as modified — never an add, delete, or
# any other path — and scripts/catalogue_sig_only.py confirms every one of
# those archives differs from its committed HEAD bytes ONLY in `.sig`
# members; a `.pub` difference (key rotation) or any other change still
# publishes. Restoring the archive(s) here — rather than teaching either
# downstream NOOP check its own "is it phantom" logic — is what lets both see
# an ordinary clean target.
filter_signature_only_touched() {
    [ -n "$touched" ] || return 0
    real_touched=""
    for target in $touched; do
        status_file=$(mktemp)
        sig_only_candidate=true
        git -C "$PKG_REPO" status --porcelain -- "docs/${target}" >"$status_file" 2>/dev/null ||
            sig_only_candidate=false
        sig_only_archives=""
        # Whole-line equality, never a basename: docs/<target>/sub/packagesite.pkg
        # carries the same basename, and the comparison below rebuilds the path
        # from the TOP-LEVEL name — so a basename match would compare the
        # untouched top-level archive against itself and discard a real change.
        # A porcelain path git chose to quote equals neither string, which fails
        # in the safe direction: the target publishes.
        expect_packagesite=" M docs/${target}/packagesite.pkg"
        expect_data=" M docs/${target}/data.pkg"
        while IFS= read -r status_line; do
            if [ "$status_line" = "$expect_packagesite" ]; then
                sig_only_archives="${sig_only_archives}${sig_only_archives:+ }packagesite.pkg"
            elif [ "$status_line" = "$expect_data" ]; then
                sig_only_archives="${sig_only_archives}${sig_only_archives:+ }data.pkg"
            else
                sig_only_candidate=false
            fi
        done <"$status_file"
        rm -f "$status_file"
        [ -n "$sig_only_archives" ] || sig_only_candidate=false

        if [ "$sig_only_candidate" = true ]; then
            for archive in $sig_only_archives; do
                old_tmp=$(mktemp)
                if git -C "$PKG_REPO" show "HEAD:docs/${target}/${archive}" >"$old_tmp" 2>/dev/null \
                    && python3 "${PFB_SRC}/scripts/catalogue_sig_only.py" --require-valid-old-signature "$old_tmp" "${PKG_REPO}/docs/${target}/${archive}" >/dev/null 2>&1
                then
                    :
                else
                    sig_only_candidate=false
                fi
                rm -f "$old_tmp"
                [ "$sig_only_candidate" = true ] || break
            done
        fi

        if [ "$sig_only_candidate" = true ]; then
            for archive in $sig_only_archives; do
                git -C "$PKG_REPO" checkout --quiet -- "docs/${target}/${archive}"
            done
            echo "publish-pkg-repo: ${target} — signature-only delta; not published"
        else
            real_touched="${real_touched}${real_touched:+"
"}${target}"
        fi
    done
    touched="$real_touched"
}

catalogue_tree_digest() {
    catalogue_pathspec=""
    for catalogue_dir in $CATALOGUE_DIRS; do
        catalogue_pathspec="${catalogue_pathspec} docs/${catalogue_dir}"
    done
    (
        # shellcheck disable=SC2086  # controlled catalogue path list
        git -C "$PKG_REPO" diff HEAD --binary -- $catalogue_pathspec
        # Includes untracked paths and index/worktree state, so file type and
        # mode changes cannot hide behind byte-identical content.
        # shellcheck disable=SC2086  # controlled catalogue path list
        git -C "$PKG_REPO" status --porcelain=v1 --untracked-files=all -- $catalogue_pathspec
    ) | sha256sum | cut -d' ' -f1
}


render_site_into_commit() {
    [ "$PUBLISH_RENDER_SITE" = 1 ] || return 0
    matrix_file=$(mktemp)
    render_out=$(mktemp)
    printf '%s' "$ROUTE_MATRIX" | jq -c \
        '[.[] | {abi: "FreeBSD:\(.freebsd_major):*", pfsense_version, variant, php_version, py_flavor, role}]' \
        >"$matrix_file"

    before=$(catalogue_tree_digest)
    render_rc=0
    python3 "${PFB_SRC}/scripts/gen_landing.py" \
        "${PKG_REPO}/docs" "$BASE_URL" \
        --site-tree "${PFB_SRC}/pkg-site" \
        --matrix "$matrix_file" >"$render_out" 2>&1 || render_rc=$?
    rm -f "$matrix_file"
    if [ "$render_rc" -ne 0 ]; then
        echo "::error::gen_landing.py failed — aborting before commit" >&2
        cat "$render_out" >&2
        rm -f "$render_out"
        exit 1
    fi
    cat "$render_out"
    rm -f "$render_out"
    after=$(catalogue_tree_digest)
    if [ "$before" != "$after" ]; then
        echo "::error::renderer changed catalogue-owned input" >&2
        git -C "$PKG_REPO" reset --quiet
        exit 1
    fi
    git -C "$PKG_REPO" add -A -- docs
    rendered=1
}

# GUARD, called right before every `git commit` below, in every mode: the
# staged diff must touch ONLY docs/<CATALOGUE_DIRS>/ paths. Backstops the
# per-target `git add` above (and promote_from_staging's `git mv`) against a
# hostile or drifted "updated <path>" report reaching outside the catalogue
# trees — a `..`-bearing target is the canonical case, never structurally
# impossible from a shell loop alone. `--no-renames`: git's own default rename
# detection can fold a non-catalogue deletion into a similar-enough addition
# under a catalogue path, so `--name-only` alone would show only the catalogue
# path and hide the deletion.
assert_catalogue_only_staged() {
    staged=$(git -C "$PKG_REPO" diff --cached --name-only --no-renames)
    if [ "$rendered" -eq 1 ]; then
        bad=$(printf '%s\n' "$staged" | grep -vE '^docs/' || true)
        message="publication commit touched path(s) outside docs:"
    else
        catalogue_alt=$(printf '%s' "$CATALOGUE_DIRS" | tr ' ' '|')
        bad=$(printf '%s\n' "$staged" | grep -vE "^docs/(${catalogue_alt})/" || true)
        message="publisher commit touched non-catalogue path(s):"
    fi
    if [ -n "$bad" ]; then
        echo "::error::${message}" >&2
        printf '%s\n' "$bad" >&2
        git -C "$PKG_REPO" reset --quiet
        exit 1
    fi
}

# Relocates every $touched (channel, varver) target under
# docs/staging/<segment>/ and restores the original committed bytes at its real
# location. A brand-new target has nothing tracked to restore — `git ls-files
# --error-unmatch` decides, never a blind `checkout --` that would abort under
# `set -e` for a path git has never seen.
stage_touched() {
    remove_docs_staging_tree
    for target in $touched; do
        ch="${target%%/*}"
        mkdir -p "${PKG_REPO}/docs/staging/${STAGING_SEGMENT}/${ch}"
        mv "${PKG_REPO}/docs/${target}" "${PKG_REPO}/docs/staging/${STAGING_SEGMENT}/${target}"
        if git -C "$PKG_REPO" ls-files --error-unmatch "docs/${target}" >/dev/null 2>&1; then
            git -C "$PKG_REPO" checkout --quiet -- "docs/${target}"
        fi
    done
    printf '%s' "$ROUTE_MATRIX" | jq -c . >"${PKG_REPO}/docs/staging/${STAGING_SEGMENT}/.route-matrix.json"
    git -C "$PKG_REPO" add -- "docs/staging/${STAGING_SEGMENT}"
}

# Moves every (channel, varver) directory found under docs/$STAGING_PREFIX/ back
# to its real location, replacing whatever is there today, and sets $touched to
# the list of targets moved. Then drops docs/staging entirely.
promote_from_staging() {
    staging_root="${PKG_REPO}/docs/${STAGING_PREFIX}"
    if [ ! -d "$staging_root" ]; then
        echo "::error::PUBLISH_STAGE=promote: no staged tree at docs/${STAGING_PREFIX} — nothing to promote" >&2
        exit 1
    fi
    touched=""
    for ch_path in "$staging_root"/*/; do
        [ -d "$ch_path" ] || continue
        ch="${ch_path%/}"
        ch="${ch##*/}"
        for varver_path in "$ch_path"*/; do
            [ -d "$varver_path" ] || continue
            varver="${varver_path%/}"
            varver="${varver##*/}"
            target="${ch}/${varver}"
            if git -C "$PKG_REPO" ls-files --error-unmatch "docs/${target}" >/dev/null 2>&1; then
                git -C "$PKG_REPO" rm -r --quiet "docs/${target}"
            else
                rm -rf "${PKG_REPO}/docs/${target}"
            fi
            mkdir -p "${PKG_REPO}/docs/${ch}"
            git -C "$PKG_REPO" mv "docs/${STAGING_PREFIX}/${target}" "docs/${target}"
            touched="${touched}${touched:+"
"}${target}"
        done
    done
    remove_docs_staging_tree
}

# GITHUB_OUTPUT for PUBLISH_STAGE=stage only ($1 = noop true|false). $touched is
# newline-separated "channel/varver" tokens, possibly empty.
emit_stage_outputs() {
    [ -n "${GITHUB_OUTPUT:-}" ] || return 0
    if [ -z "$touched" ]; then
        touched_json='[]'
    else
        touched_json=$(printf '%s\n' "$touched" | jq -Rc . | jq -sc .)
    fi
    {
        printf 'staging_prefix=%s\n' "$stage_prefix"
        printf 'touched=%s\n' "$touched_json"
        printf 'noop=%s\n' "$1"
    } >>"$GITHUB_OUTPUT"
}

attempt=1
while [ "$attempt" -le "$MAX_PUSH_ATTEMPTS" ]; do
    echo "publish-pkg-repo: sync attempt ${attempt}/${MAX_PUSH_ATTEMPTS} — fetching origin/main"
    git -C "$PKG_REPO" fetch --quiet origin main
    git -C "$PKG_REPO" checkout --quiet -B main origin/main
    # checkout -B restores tracked files. Untracked or ignored publication
    # leftovers from a rejected push survive unless cleaned. Scope to docs/ so
    # unrelated repository-root debris stays untouched.
    git -C "$PKG_REPO" clean -fdx -- docs

    case "$PUBLISH_STAGE" in
        promote)
            # --- promote: move a staged tree live; never runs the publisher ---
            promote_from_staging
            # A staged prefix carrying no (channel, varver) directory at all (a
            # stray file, an empty tree) is not a valid promote — committing
            # would advance main while promoting nothing, silently.
            [ -n "$touched" ] || {
                echo "::error::PUBLISH_STAGE=promote: no <channel>/<varver> under docs/${STAGING_PREFIX}" >&2
                exit 1
            }
            render_site_into_commit
            commit_message=$(printf 'publish: %s -> %s\n\npfBlockerNG-Release-Tag: %s\npfBlockerNG-Source-Run-Id: %s\npfBlockerNG-Promoted-From: %s\n' \
                "$RELEASE_TAG" "$DESTINATIONS" "$RELEASE_TAG" "$SOURCE_RUN_ID" "$STAGING_PREFIX")
            ;;
        discard)
            # --- discard: drop a staged tree; never runs the publisher ---------
            staging_dir="${PKG_REPO}/docs/${STAGING_PREFIX}"
            if [ ! -d "$staging_dir" ]; then
                # A discard after a failed/already-discarded stage must be safe.
                echo "publish-pkg-repo: DISCARD NOOP — nothing staged at docs/${STAGING_PREFIX}."
                exit 0
            fi
            if git -C "$PKG_REPO" ls-files --error-unmatch "docs/${STAGING_PREFIX}" >/dev/null 2>&1; then
                git -C "$PKG_REPO" rm -r --quiet "docs/${STAGING_PREFIX}"
            else
                rm -rf "$staging_dir"
            fi
            parent_staging="${PKG_REPO}/docs/staging"
            if [ -d "$parent_staging" ] && [ -z "$(find "$parent_staging" -mindepth 1 -print -quit)" ]; then
                rmdir "$parent_staging"
            fi
            commit_message=$(printf 'publish: discard %s\n\npfBlockerNG-Source-Run-Id: %s\n' "$STAGING_PREFIX" "$SOURCE_RUN_ID")
            ;;
        direct | stage)
            # --- verify + assemble (never runs git) ----------------------------
            # A non-zero exit here is fatal to the WHOLE run, on the spot: no git add,
            # no commit, no push follows. The publisher's own stderr (already tagged
            # ::error:: on failure) reaches the job log via the redirect below.
            out_file=$(mktemp)
            # Cleanup is a trap, deliberately NOT a manual `rm -f` paired with the
            # failure branch's `exit 1` below: an `rm` immediately before an `exit`
            # that later gets removed (by accident, by a future edit) would leave the
            # NEXT line — an unconditional `cat "$out_file"` on the success path —
            # tripping over a missing file and aborting via `set -e` for an unrelated
            # reason, which would make the exit-1 guard's own removal invisible to any
            # test asserting only "did it abort". The trap fires once, at actual
            # script exit, however that exit happens; nothing on the path between here
            # and there depends on `$out_file` already being gone.
            trap 'rm -f "$out_file"' EXIT
            # `cmd || publish_rc=$?` — not `if ! cmd; then` — because the command to run
            # differs per mode: the failure must be captured from inside a `case` arm,
            # and a non-final component of an OR list (the assignment is always the
            # list's own last, always-successful component) is exempt from `set -e`,
            # same idiom as `touched=$(...) || true` further down.
            publish_rc=0
            case "$PUBLISH_KIND" in
                tagged) publisher_script="publish_release.py" ;;
                nightly) publisher_script="publish_nightly.py" ;;
            esac
            case "$PUBLISH_KIND" in
                tagged)
                    set -- \
                        --source-repository "$SOURCE_REPOSITORY" \
                        --release-id "$RELEASE_ID" \
                        --release-tag "$RELEASE_TAG" \
                        --source-sha "$SOURCE_SHA" \
                        --destinations "$DESTINATIONS" \
                        --source-run-id "$SOURCE_RUN_ID" \
                        --assets-dir "$ASSETS_DIR" \
                        --pkg-repo "$PKG_REPO"
                    if [ -n "${HANDOFF_FILE:-}" ]; then
                        set -- "$@" --handoff "$HANDOFF_FILE"
                    fi
                    if [ -n "${COMPATIBILITY_ROUTE_MATRIX:-}" ]; then
                        set -- "$@" --compatibility-route-matrix "$COMPATIBILITY_ROUTE_MATRIX"
                    fi
                    if [ -n "${RELEASE_NOTES_FILE:-}" ]; then
                        set -- "$@" --notes-file "$RELEASE_NOTES_FILE"
                    fi
                    ;;
                nightly)
                    set -- \
                        --handoff "$HANDOFF_FILE" \
                        --results-dir "$RESULTS_DIR" \
                        --pkg-repo "$PKG_REPO" \
                        --source-run-id "$SOURCE_RUN_ID"
                    ;;
            esac
            if [ -n "${PFB_SIGN_KEY:-}" ]; then
                set -- "$@" --sign-key "$PFB_SIGN_KEY"
            fi
            python3 "${PFB_SRC}/scripts/${publisher_script}" "$@" >"$out_file" 2>&1 || publish_rc=$?
            if [ "$publish_rc" -ne 0 ]; then
                echo "::error::${publisher_script} failed — aborting before any git mutation" >&2
                cat "$out_file" >&2
                exit 1
            fi
            cat "$out_file"
            touched=$(grep '^updated ' "$out_file" | sed 's/^updated //') || true
            trap - EXIT
            rm -f "$out_file"

            filter_signature_only_touched

            # --- stage: drop a phantom-touched target BEFORE it can be staged -----
            # The publisher's own "updated <target>" report and the tree's real
            # state can, in principle, disagree (a write that resolves to
            # byte-identical content, a mid-fix regression). Filtering here, before
            # stage_touched's own mv, means the empty-touched branch just below
            # (unconditional for every mode) already handles "all dropped" as the
            # ordinary NOOP case — no separate code path needed.
            if [ "$PUBLISH_STAGE" = stage ] && [ -n "$touched" ]; then
                real_touched=""
                for target in $touched; do
                    if [ -n "$(git -C "$PKG_REPO" status --porcelain -- "docs/${target}")" ]; then
                        real_touched="${real_touched}${real_touched:+"
"}${target}"
                    else
                        echo "publish-pkg-repo: stage — ${target} reported updated but unchanged; not staged"
                    fi
                done
                touched="$real_touched"
            fi

            if [ -z "$touched" ]; then
                if [ "$PUBLISH_STAGE" = stage ]; then
                    emit_stage_outputs true
                    echo "publish-pkg-repo: STAGE NOOP — nothing to gate."
                    echo "publish-pkg-repo: NOOP — nothing touched, nothing to commit."
                    exit 0
                elif [ "$PUBLISH_RENDER_SITE" = 1 ]; then
                    render_site_into_commit
                    if git -C "$PKG_REPO" diff --cached --quiet; then
                        echo "publish-pkg-repo: NOOP — catalogue and site already current."
                        exit 0
                    fi
                else
                    echo "publish-pkg-repo: NOOP — nothing touched, nothing to commit."
                    exit 0
                fi
            elif [ "$PUBLISH_STAGE" = stage ]; then
                # --- stage: relocate the publisher's output, never serve it --------
                stage_touched
            else
                # --- direct/nightly: stage EXACTLY what changed — never -A / . -----
                stage_touched_targets
                render_site_into_commit
                if git -C "$PKG_REPO" diff --cached --quiet; then
                    echo "publish-pkg-repo: NOOP — the publisher reported changes but nothing is staged; discarding."
                    git -C "$PKG_REPO" reset --quiet
                    exit 0
                fi
            fi

            if [ "$PUBLISH_STAGE" = stage ]; then
                commit_message=$(printf 'publish: stage %s -> %s\n\npfBlockerNG-Release-Tag: %s\npfBlockerNG-Source-Run-Id: %s\npfBlockerNG-Staging-Prefix: %s\n' \
                    "$RELEASE_TAG" "$DESTINATIONS" "$RELEASE_TAG" "$SOURCE_RUN_ID" "$stage_prefix")
            else
                case "$PUBLISH_KIND" in
                    tagged)
                        commit_message=$(printf 'publish: %s -> %s\n\npfBlockerNG-Release-Tag: %s\npfBlockerNG-Source-Run-Id: %s\n' \
                            "$RELEASE_TAG" "$DESTINATIONS" "$RELEASE_TAG" "$SOURCE_RUN_ID")
                        ;;
                    nightly)
                        # jq -er: a missing/null pkg_version aborts here (via
                        # set -e) before any commit — same containment rule as a non-zero
                        # exit from the publisher itself further up.
                        nightly_pkg_version=$(jq -er '.pkg_version' "$HANDOFF_FILE")
                        commit_message=$(printf 'publish: nightly %s -> ["nightly"]\n\npfBlockerNG-Nightly-Version: %s\npfBlockerNG-Source-Run-Id: %s\npfBlockerNG-Nightly-Artifact-Ref: %s\n' \
                            "$nightly_pkg_version" "$nightly_pkg_version" "$SOURCE_RUN_ID" "$NIGHTLY_ARTIFACT_REF")
                        ;;
                esac
            fi
            ;;
    esac

    assert_catalogue_only_staged

    # The identity comes from per-invocation -c flags, not repo config: a bare CI
    # checkout carries no git identity and this script must not depend on one.
    # A workflow provisions the signing key file; an empty commit.gpgsign is git's
    # false, so the local path needs no second invocation. Refuse to write an
    # unsigned catalogue commit from Actions, whatever provisioned the checkout.
    if [ -z "${PFB_BOT_SIGNING_KEY_FILE:-}" ] && [ -n "${GITHUB_ACTIONS:-}" ]; then
        echo "::error::PFB_BOT_SIGNING_KEY_FILE is not set — refusing an unsigned catalogue commit" >&2
        exit 1
    fi

    git -C "$PKG_REPO" \
        -c user.name="pfblockerng-bot" \
        -c user.email="293667935+pfblockerng-bot@users.noreply.github.com" \
        -c gpg.format=ssh \
        -c user.signingkey="${PFB_BOT_SIGNING_KEY_FILE:-}" \
        -c commit.gpgsign="${PFB_BOT_SIGNING_KEY_FILE:+true}" \
        commit --quiet -m "$commit_message"

    if push_out=$(git -C "$PKG_REPO" push origin HEAD:main 2>&1); then
        printf '%s\n' "$push_out" >&2
        echo "publish-pkg-repo: ADVANCE — pushed $(git -C "$PKG_REPO" rev-parse HEAD)"
        if [ "$PUBLISH_STAGE" = stage ]; then
            # The only way to reach a commit under PUBLISH_STAGE=stage is via
            # stage_touched (the empty-touched branch above always exits 0
            # first) — there is always something to gate here.
            emit_stage_outputs false
        fi
        exit 0
    fi
    printf '%s\n' "$push_out" >&2

    # Retry only a genuine non-fast-forward rejection (another run advanced
    # main); anything else (auth, network, protected-branch policy) is a hard
    # failure and must not be retried.
    if ! printf '%s' "$push_out" | grep -qiE 'non-fast-forward|fetch first|\[rejected\]'; then
        echo "::error::push failed for a reason other than remote contention — aborting without retry" >&2
        exit 1
    fi

    echo "publish-pkg-repo: push rejected (attempt ${attempt}/${MAX_PUSH_ATTEMPTS}) — another run advanced main; re-syncing and retrying" >&2
    attempt=$((attempt + 1))
done

echo "::error::push rejected ${MAX_PUSH_ATTEMPTS} times in a row; giving up" >&2
exit 1
