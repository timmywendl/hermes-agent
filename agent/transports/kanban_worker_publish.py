"""Bounded, one-shot publication for a claimed native Worker."""

from __future__ import annotations

import json
import os
import re
import shlex
import sqlite3
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import quote


def _github_url(repo: str) -> str:
    if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}", repo)
            or ".." in repo or repo.endswith(".")):
        raise ValueError("publication repository is not a canonical GitHub target")
    return f"https://github.com/{repo}.git"


def _profile_credentials(assignee: str, workspace: Path) -> tuple[dict[str, str], str, str, str]:
    """Resolve a protected Profile dotenv token or protected gh file login."""
    from agent.secret_scope import load_env_file
    from agent.transports.kanban_worker_commit import _validate_worker_policy
    from hermes_cli.kanban_pr_acceptance import _assignee_profile_home, _gh_env
    from hermes_constants import get_hermes_home
    from hermes_platform.host.facts import os_family
    from hermes_platform.resolver import locate_command

    if os_family() != "darwin":
        raise ValueError("publication credential isolation is not qualified on this host")
    _validate_worker_policy(workspace)
    profile_home = _assignee_profile_home(assignee)
    if not profile_home or Path(profile_home).resolve() != Path(get_hermes_home()).resolve():
        raise ValueError("publication Profile does not match the Worker Profile")
    profile = Path(profile_home).resolve(strict=True)
    if profile.is_relative_to(workspace):
        raise ValueError("publication Profile credential file is not isolated")
    git, gh = locate_command("git").command, locate_command("gh").command
    if not git or not gh:
        raise ValueError("Git or GitHub CLI is unavailable")
    for executable in (git[0], gh[0]):
        if not Path(executable).is_absolute() or Path(executable).resolve().is_relative_to(workspace):
            raise ValueError("publication executable is not trusted")
    token = load_env_file(profile / ".env").get("GH_TOKEN")
    selected = _gh_env(profile_home) or {}
    if selected.get("GH_TOKEN"):
        if not token or selected["GH_TOKEN"] != token or any(c in token for c in "\r\n\x00"):
            raise ValueError("Profile-scoped GH_TOKEN source is unavailable or ambiguous")
        credentials = {"GH_TOKEN": token}
    else:
        if token:
            raise ValueError("Profile-scoped GH_TOKEN is not selected")
        credentials, keychain = _protected_gh_config(selected, workspace)
        if keychain:
            credentials = _keychain_credentials(credentials, git[0], gh[0])
    return credentials, git[0], gh[0], str(profile)


def _protected_gh_config(selected: dict[str, str], workspace: Path) -> tuple[dict[str, str], bool]:
    """Use the selected gh login only from a pinned, inaccessible config directory."""
    import hermes_yaml as yaml
    from agent.transports.codex_app_server import WORKER_POLICY_ENV

    if selected.get("GITHUB_TOKEN"):
        raise ValueError("Profile-scoped GITHUB_TOKEN source is not qualified")
    config = Path(selected.get("GH_CONFIG_DIR") or (Path.home() / ".config" / "gh")).expanduser().resolve()
    try:
        policy = json.loads(os.environ.get(WORKER_POLICY_ENV, ""))
    except (TypeError, ValueError):
        raise ValueError("worker filesystem policy evidence is unavailable") from None
    if not isinstance(policy, dict):
        raise ValueError("worker filesystem policy evidence is malformed")
    if config.is_relative_to(workspace) or not any(
        mode == "deny" and config.is_relative_to(Path(path)) for path, mode in policy.items()
    ):
        raise ValueError("GitHub config directory is not protected from the Worker")
    try:
        data = yaml.safe_load((config / "hosts.yml").read_text(encoding="utf-8"))
        host = data["github.com"]
        user = host.get("user")
        users = host.get("users") or {}
        token = host.get("oauth_token") or (users.get(user) or {}).get("oauth_token")
        if not token and (not isinstance(user, str) or not user):
            raise ValueError("GitHub login has no selected account")
        if token is not None and (not isinstance(token, str) or not token):
            raise ValueError("file-backed GitHub token is malformed")
    except (OSError, TypeError, KeyError, AttributeError, yaml.YAMLError):
        raise ValueError("file-backed GitHub login is unavailable or malformed") from None
    return {"GH_CONFIG_DIR": str(config)}, not bool(token)


def _keychain_credentials(config: dict[str, str], git: str, gh: str) -> dict[str, str]:
    """Resolve the selected gh login in the trusted process; never pass it to the Worker shell."""
    env = _child_env(config, git, gh, str(Path.home()))
    result = subprocess.run([gh, "auth", "token", "--hostname", "github.com"], env=env,
                            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30, check=True)
    token = result.stdout.strip()
    if not token or any(c in token for c in "\r\n\x00"):
        raise ValueError("selected GitHub login did not provide a usable token")
    return {"GH_TOKEN": token}


def _child_env(credentials: dict[str, str], git: str, gh: str, home: str) -> dict[str, str]:
    """No ambient proxy, Git config, or unrelated credentials reach publishing."""
    return {
        "PATH": os.pathsep.join((str(Path(gh).parent), str(Path(git).parent), os.defpath)),
        "HOME": home, **credentials, "GH_HOST": "github.com", "GH_PROMPT_DISABLED": "1",
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_SYSTEM": os.devnull, "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0", "GIT_NO_LAZY_FETCH": "1", "GIT_NO_REPLACE_OBJECTS": "1",
    }


def _push_exact(common: Path, head: str, branch: str, url: str, git: str, gh: str, env: dict[str, str]) -> None:
    """Push one object/ref from an isolated throwaway Git config, without force."""
    objects = (common / "objects").resolve(strict=True)
    if "\n" in str(objects) or "\r" in str(objects):
        raise ValueError("Git object path cannot be represented safely")
    with tempfile.TemporaryDirectory(prefix="hermes-publish-", dir=env["HOME"]) as temp:
        root = Path(temp); template = root / "empty-template"; template.mkdir()
        bare = root / "bare.git"
        subprocess.run([git, "init", "--bare", "--quiet", f"--template={template}", str(bare)],
                       env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=30, check=True)
        (bare / "objects" / "info" / "alternates").write_text(str(objects) + "\n", encoding="utf-8")
        helper = "!" + shlex.quote(gh) + " auth git-credential"
        subprocess.run([git, "-C", str(bare), "-c", "credential.helper=", "-c", f"credential.helper={helper}",
                        "-c", "http.followRedirects=false", "push", "--no-verify", "--", url,
                        f"{head}:refs/heads/{branch}"], env=env, stdin=subprocess.DEVNULL,
                       capture_output=True, timeout=120, check=True)


def _create_draft(repo: str, base: str, branch: str, title: str, gh: str, env: dict[str, str]) -> str:
    request = json.dumps({"title": title, "head": branch, "base": base, "draft": True})
    result = subprocess.run([gh, "api", "--hostname", "github.com", "--method", "POST",
                             f"repos/{repo}/pulls", "--input", "-"], input=request, text=True,
                            env=env, capture_output=True, timeout=60, check=True)
    data = json.loads(result.stdout)
    if not isinstance(data, dict) or not isinstance(data.get("html_url"), str):
        raise ValueError("GitHub did not return an exact Draft PR URL")
    return data["html_url"]


def _no_conflicting_prs(repo: str, branch: str, env: dict[str, str]) -> bool:
    from hermes_cli.kanban_pr_acceptance import _api

    owner = repo.split('/')[0]
    pages = _api(f'repos/{repo}/pulls?state=all&head={quote(owner + ":" + branch, safe="")}&per_page=100',
                 paginate=True, child_env=env)
    return isinstance(pages, list) and bool(pages) and all(isinstance(page, list) and not page for page in pages)


def _require_clean_head(workspace: Path, git_dir: Path, branch: str, head: str) -> None:
    from agent.transports.kanban_worker_commit import _trusted_git

    current = _trusted_git(workspace, git_dir, "rev-parse", "HEAD")
    active_branch = _trusted_git(workspace, git_dir, "branch", "--show-current")
    clean = _trusted_git(workspace, git_dir, "status", "--porcelain", "--untracked-files=all")
    flags = _trusted_git(workspace, git_dir, "ls-files", "-v", "-z", "--")
    hidden = any(entry and (entry[0].islower() or entry.startswith("S "))
                 for entry in flags.stdout.split("\x00"))
    if (current.returncode or current.stdout.strip() != head or active_branch.returncode
            or active_branch.stdout.strip() != branch or clean.returncode or clean.stdout.strip()
            or flags.returncode or hidden):
        raise ValueError("publication requires the exact clean committed workspace")


def _publication_authority(conn, task_id, run_id, claim_lock):
    from agent.transports.kanban_worker_commit import _ordinary_developer_claim
    from hermes_cli import kanban_execution_grant as keg

    state = keg._transition_state(conn, task_id, "worker_publication", expected_run_id=run_id)
    if state is not None:
        if state[2]["name"] != "developer":
            raise ValueError("only the developer phase may publish")
        return state, keg.validate_source_boundary(conn, state[1])
    if not _ordinary_developer_claim(conn, task_id, run_id, claim_lock):
        raise ValueError("publication lacks current developer authority")
    return None, None


def _require_pr_title(title: str) -> None:
    if (not isinstance(title, str) or not title.strip() or len(title) > 256
            or any(ord(char) < 32 for char in title)):
        raise ValueError("publication requires a valid single-line PR title")


def _revision_handoff(conn, task_id, run_id, repo, base, branch):
    """Only an already verified original handoff can authorize a push-only revision."""
    from hermes_cli import kanban_pr_acceptance_store as store

    prior = store._wave2_event(conn, task_id, 'wave2_handoff')
    attempt = store._wave2_event(conn, task_id, 'wave2_publication_attempt')
    if not prior or not attempt or not store._valid_first_handoff(conn, task_id, attempt):
        return None
    data = prior[1]
    if (data.get('run_id') == run_id or not re.fullmatch(r'[0-9a-f]{40}', str(data.get('head') or ''))
            or any(data.get(k) != v for k, v in
            {'base': base, 'branch': branch}.items()) or not isinstance(data.get('url'), str)
            or not data['url'].startswith(f'https://github.com/{repo}/pull/')):
        raise ValueError('previous review handoff differs from the revision target')
    return data


def _require_unspent_push(conn, task_id, run_id, revision, initial_recovery=None):
    if conn.execute("SELECT 1 FROM task_events WHERE task_id=? AND run_id=? AND kind='wave2_push_attempt'",
                    (task_id, run_id)).fetchone() or (revision is None and conn.execute(
                    "SELECT 1 FROM task_events WHERE task_id=? AND kind IN "
                    "('wave2_push_attempt','wave2_publication_attempt')", (task_id,)).fetchone()
                    and initial_recovery is None):
        raise ValueError("publication was already attempted; operator reconciliation is required")


def _require_current_intent(conn, task_id, run_id, repo, base, branch, head, revision, initial_recovery=None):
    from hermes_cli import kanban_pr_acceptance_store as store

    target = {"repo": repo, "base": base, "branch": branch}
    intent = store._wave2_event(conn, task_id, "wave2_publication_intent", run_id)
    _require_unspent_push(conn, task_id, run_id, revision, initial_recovery)
    if (store._authorized_publication_target(conn, task_id) != target or not intent
            or any(intent[1].get(k) != v for k, v in {**target, "head": head}.items())
            or _revision_handoff(conn, task_id, run_id, repo, base, branch) != revision):
        raise ValueError("publication intent differs or the one-shot attempt is already spent")
    return target


def _prior_initial_push(conn, task_id, run_id, intent):
    """Recognize one prior push when no PR creation has ever been reserved."""
    from hermes_cli import kanban_pr_acceptance_store as store

    rows = conn.execute("SELECT id,run_id FROM task_events WHERE task_id=? AND kind='wave2_push_attempt'",
                        (task_id,)).fetchall()
    if (len(rows) != 1 or rows[0][1] == run_id or conn.execute(
            "SELECT 1 FROM task_events WHERE task_id=? AND kind='wave2_publication_attempt'", (task_id,)).fetchone()):
        return None
    event = store._wave2_event(conn, task_id, 'wave2_push_attempt')
    prior = store._wave2_event(conn, task_id, 'wave2_publication_intent', rows[0][1])
    current = store._wave2_event(conn, task_id, 'wave2_publication_intent', run_id)
    if (event and event[1] == intent and prior and current and prior[0] < event[0]
            and prior[1] == current[1] and all(prior[1].get(k) == v for k, v in intent.items())):
        return event[0]
    return None


def _prior_initial_attempt(conn, task_id, run_id, intent):
    """Recognize a spent create reservation with an identical new Run intent."""
    from hermes_cli import kanban_pr_acceptance_store as store

    rows = conn.execute("SELECT id,run_id FROM task_events WHERE task_id=? AND kind='wave2_publication_attempt'",
                        (task_id,)).fetchall()
    if (len(rows) != 1 or rows[0][1] == run_id or conn.execute(
            "SELECT 1 FROM task_events WHERE task_id=? AND kind='wave2_handoff'", (task_id,)).fetchone()):
        return None
    attempt = store._wave2_event(conn, task_id, 'wave2_publication_attempt')
    previous = store._wave2_event(conn, task_id, 'wave2_publication_intent', rows[0][1])
    current = store._wave2_event(conn, task_id, 'wave2_publication_intent', run_id)
    if (attempt and previous and current and previous[0] < attempt[0]
            and previous[1] == attempt[1] == current[1]
            and all(current[1].get(k) == v for k, v in intent.items())):
        return attempt[0]
    return None


def _finish_revision(conn, task, admission, workspace, git_dir, state, source_paths, revision, intent, env):
    from hermes_cli import kanban_db as kb, kanban_db_workspace as kbw
    from hermes_cli import kanban_execution_grant as keg, kanban_pr_acceptance as ghapi

    if not ghapi.verify_publication(revision['url'], intent, assignee=task.assignee, child_env=env):
        raise ValueError("revised Draft PR identity is UNKNOWN")
    with kb.write_txn(conn):
        kbw._check_workspace_claim(conn, task)
        kbw._verify_admitted_checkout(workspace, admission, initial=False)
        _require_clean_head(workspace, git_dir, intent['branch'], intent['head'])
        if keg._transition_state(conn, task.id, "worker_publication", expected_run_id=task.current_run_id) != state:
            raise ValueError("authority changed after revision push")
        if state is not None:
            keg._revalidate_source_boundary(conn, state[1], source_paths)
    return {"status": "PUBLISHED", "published_pr": revision['url'], "head_sha": intent['head']}


def _prior_revision_push(conn, task_id, run_id, intent):
    from hermes_cli import kanban_pr_acceptance_store as store

    event = store._wave2_event(conn, task_id, 'wave2_push_attempt')
    handoff = store._wave2_event(conn, task_id, 'wave2_handoff')
    if not event or not handoff or event[0] <= handoff[0] or event[1] != intent:
        return None
    row = conn.execute('SELECT run_id FROM task_events WHERE id=? AND task_id=?', (event[0], task_id)).fetchone()
    prior_intent = store._wave2_event(conn, task_id, 'wave2_publication_intent', row[0]) if row else None
    current_intent = store._wave2_event(conn, task_id, 'wave2_publication_intent', run_id)
    return event[0] if (row and row[0] != run_id and prior_intent
                        and current_intent and prior_intent[1] == current_intent[1]
                        and handoff[0] < prior_intent[0] < event[0]
                        and all(prior_intent[1].get(k) == v for k, v in intent.items())) else None


def _check_remote_before_push(repo, base, branch, revision, assignee, env, recovered_head=None):
    from hermes_cli import kanban_pr_acceptance as ghapi

    if revision:
        old = {"repo": repo, "base": base, "branch": branch, "head": revision['head']}
        if not ghapi.verify_publication(revision['url'], old, assignee=assignee, child_env=env):
            if recovered_head:
                recovered = {**old, 'head': recovered_head}
                if ghapi.verify_publication(revision['url'], recovered, assignee=assignee, child_env=env):
                    return True
            raise ValueError("existing Draft PR identity is UNKNOWN")
    elif not _no_conflicting_prs(repo, branch, env):
        raise ValueError("existing PR state is not clear before push")
    return False


def _record_push_or_recovery(conn, task_id, run_id, target, intent, recovered, prior_push):
    from hermes_cli import kanban_db as kb

    if recovered and _prior_revision_push(conn, task_id, run_id, intent) != prior_push:
        raise ValueError("revision recovery evidence changed")
    kb._append_event(conn, task_id, "wave2_push_attempt", {**target, "head": intent['head']}, run_id=run_id)


def _readback_initial(conn, task, admission, workspace, git_dir, state, source_paths, intent, attempt_id, env):
    from hermes_cli import kanban_db as kb, kanban_db_workspace as kbw, kanban_pr_acceptance as ghapi

    matched = ghapi.reconcile_publication(**intent, assignee=task.assignee, child_env=env)
    if not matched:
        raise ValueError("original Draft PR identity is UNKNOWN")
    with kb.write_txn(conn):
        kbw._check_workspace_claim(conn, task)
        if _prior_initial_attempt(conn, task.id, task.current_run_id, intent) != attempt_id:
            raise ValueError("original publication recovery evidence changed")
        if not conn.execute("SELECT 1 FROM task_events WHERE task_id=? AND run_id=? AND kind='wave2_publication_recovered'",
                            (task.id, task.current_run_id)).fetchone():
            kb._append_event(conn, task.id, 'wave2_publication_recovered',
                             {**intent, 'attempt_id': attempt_id, 'url': matched}, run_id=task.current_run_id)
    return _finish_revision(conn, task, admission, workspace, git_dir, state, source_paths,
                            {'url': matched}, intent, env)


def _reserve_creation(conn, task, admission, workspace, git_dir, state, source_paths, intent, initial_recovery):
    from agent.transports.kanban_worker_commit import _ordinary_developer_claim
    from hermes_cli import kanban_db as kb, kanban_db_workspace as kbw, kanban_execution_grant as keg
    from hermes_cli import kanban_pr_acceptance_store as store

    with kb.write_txn(conn):
        kbw._check_workspace_claim(conn, task)
        kbw._verify_admitted_checkout(workspace, admission, initial=False)
        _require_clean_head(workspace, git_dir, intent['branch'], intent['head'])
        if keg._transition_state(conn, task.id, 'worker_publication', expected_run_id=task.current_run_id) != state:
            raise ValueError('authority changed before PR reservation')
        if state is not None:
            keg._revalidate_source_boundary(conn, state[1], source_paths)
        elif not _ordinary_developer_claim(conn, task.id, task.current_run_id, task.claim_lock):
            raise ValueError('developer claim changed before PR reservation')
        if initial_recovery is not None:
            if _prior_initial_push(conn, task.id, task.current_run_id, intent) != initial_recovery:
                raise ValueError('initial push recovery evidence changed before PR reservation')
            kb._append_event(conn, task.id, 'wave2_push_recovered', intent, run_id=task.current_run_id)
        if not store.record_publication_intent(conn, task.id, run_id=task.current_run_id, claim_lock=task.claim_lock,
                                               **intent, attempt=True, _allow_nested=True):
            raise ValueError('one-shot PR creation reservation was refused')


def publish_claimed(task_id: str, run_id: int, claim_lock: str, repo: str, base: str,
                    branch: str, head: str) -> dict:
    """Publish once; a later Run may recover only exact, verified prior effects."""
    from agent.transports.kanban_worker_commit import (
        _ordinary_developer_claim, _reject_git_includes, _reject_replacement_refs,
        _validate_git_environment, _validate_worker_policy,
    )
    from hermes_cli import kanban_db as kb, kanban_db_connect as kbc, kanban_db_workspace as kbw
    from hermes_cli import kanban_execution_grant as keg, kanban_pr_acceptance as ghapi
    from hermes_cli import kanban_pr_acceptance_store as store

    url = _github_url(repo)
    if not store.valid_publication_target({"repo": repo, "base": base, "branch": branch}, repo=repo):
        raise ValueError("publication target is invalid")
    if not re.fullmatch(r"[0-9a-f]{40}", head):
        raise ValueError("publication HEAD must be an exact commit")
    with kbc.connect_closing() as conn:
        task = kb.get_task(conn, task_id)
        if not task or task.current_run_id != run_id or task.claim_lock != claim_lock or not task.assignee:
            raise ValueError("publication requires the exact assigned Task, Run and Claim")
        _require_pr_title(task.title)
        revision = _revision_handoff(conn, task_id, run_id, repo, base, branch)
        target_intent = {"repo": repo, "base": base, "branch": branch, "head": head}
        initial_recovery = _prior_initial_push(conn, task_id, run_id, target_intent) if revision is None else None
        prior_attempt = _prior_initial_attempt(conn, task_id, run_id, target_intent) if revision is None else None
        if prior_attempt is None:
            _require_unspent_push(conn, task_id, run_id, revision, initial_recovery)
        admission = kbw._created_workspace_admission(conn, task_id)
        binding = kbw._read_workspace_binding(conn, task)
        if (not admission or not binding or binding.get("admission") != admission
                or binding.get("run_id") != run_id or binding.get("claim_lock") != claim_lock
                or admission["repo"] != repo or admission["branch_name"] != branch):
            raise ValueError("publication workspace identity differs from admission")
        workspace = Path(admission["workspace_path"]).resolve(strict=True)
        _validate_worker_policy(workspace)
        _validate_git_environment(workspace)
        kbw._check_workspace_claim(conn, task)
        kbw._verify_admitted_checkout(workspace, admission, initial=False)
        common = Path(admission["common_dir"]).resolve(strict=True)
        git_dir = Path(kbw._required_git(workspace, "rev-parse", "--absolute-git-dir")).resolve(strict=True)
        if git_dir.parent != common / "worktrees":
            raise ValueError("publication Git directory differs from admission")
        _reject_git_includes(workspace, git_dir)
        _reject_replacement_refs(workspace, git_dir)
        _require_clean_head(workspace, git_dir, branch, head)
        state, source_paths = _publication_authority(conn, task_id, run_id, claim_lock)
        credentials, git, gh, profile = _profile_credentials(task.assignee, workspace)
        with tempfile.TemporaryDirectory(prefix="hermes-publish-home-", dir=profile) as child_home:
            env = _child_env(credentials, git, gh, child_home)
            if prior_attempt is not None:
                return _readback_initial(conn, task, admission, workspace, git_dir, state, source_paths,
                                         target_intent, prior_attempt, env)
            prior_push = _prior_revision_push(conn, task_id, run_id, target_intent) if revision else None
            recovered = _check_remote_before_push(repo, base, branch, revision, task.assignee, env,
                                                  head if prior_push else None)
            with kb.write_txn(conn):
                kbw._check_workspace_claim(conn, task)
                kbw._verify_admitted_checkout(workspace, admission, initial=False)
                _reject_git_includes(workspace, git_dir)
                _reject_replacement_refs(workspace, git_dir)
                _require_clean_head(workspace, git_dir, branch, head)
                if keg._transition_state(conn, task_id, "worker_publication", expected_run_id=run_id) != state:
                    raise ValueError("Grant state changed before publication")
                if state is not None:
                    keg._revalidate_source_boundary(conn, state[1], source_paths)
                elif not _ordinary_developer_claim(conn, task_id, run_id, claim_lock):
                    raise ValueError("developer claim changed before publication")
                target = _require_current_intent(conn, task_id, run_id, repo, base, branch, head, revision,
                                                 initial_recovery)
                if initial_recovery is None:
                    _record_push_or_recovery(conn, task_id, run_id, target, target_intent, recovered, prior_push)
                elif _prior_initial_push(conn, task_id, run_id, target_intent) != initial_recovery:
                    raise ValueError("initial push recovery evidence changed")
            if recovered:
                return _finish_revision(conn, task, admission, workspace, git_dir, state, source_paths,
                                        revision, target_intent, env)
            if initial_recovery is None:
                _push_exact(common, head, branch, url, git, gh, env)
            if revision:
                intent = {"repo": repo, "base": base, "branch": branch, "head": head}
                return _finish_revision(conn, task, admission, workspace, git_dir, state, source_paths,
                                        revision, intent, env)
            if not ghapi.publication_ready(repo, base, branch, head, assignee=task.assignee, child_env=env):
                raise ValueError("pushed ref or existing PR state is UNKNOWN")
            _reserve_creation(conn, task, admission, workspace, git_dir, state, source_paths,
                              target_intent, initial_recovery)
            pr_url = _create_draft(repo, base, branch, task.title, gh, env)
            intent = {"repo": repo, "base": base, "branch": branch, "head": head}
            if not ghapi.verify_publication(pr_url, intent, assignee=task.assignee, child_env=env):
                raise ValueError("created Draft PR identity is UNKNOWN")
            with kb.write_txn(conn):
                kbw._check_workspace_claim(conn, task)
                kbw._verify_admitted_checkout(workspace, admission, initial=False)
                _require_clean_head(workspace, git_dir, branch, head)
                if keg._transition_state(conn, task_id, "worker_publication", expected_run_id=run_id) != state:
                    raise ValueError("authority changed after PR creation")
                if state is not None:
                    keg._revalidate_source_boundary(conn, state[1], source_paths)
            return {"status": "PUBLISHED", "published_pr": pr_url, "head_sha": head}
