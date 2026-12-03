"""Resume a local /goal in Codex Desktop across saved accounts."""
from __future__ import annotations

import base64
import json
import os
import sqlite3
import subprocess
import time
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path
from threading import Event
from typing import Callable
from uuid import UUID

import engine
import usage


_USAGE_LIMIT = "usage_limited"
_GOAL_STOP = {
    "complete": "Goal completed.",
    "blocked": "Goal blocked. Reopen the chat to review it.",
    "budget_limited": "Goal reached its token budget.",
}
CHAT_LINK_EXAMPLE = "codex://threads/12345678-1234-4abc-8def-1234567890ab"
TEST_PASSED = "Test passed"
TEST_FAILED = "Test failed"
_RESUMABLE = ("paused", _USAGE_LIMIT)
_QUOTA_POLL_SECONDS = 300


@dataclass(frozen=True)
class Progress:
    account: str = ""
    switches: int = 0
    spent: float = 0.0
    retry_at: float | None = None
    phase: str = "Preparing"


class Stopped(Exception):
    pass


def chat_id(link: str) -> str:
    return str(UUID(link.strip().removeprefix("codex://threads/")))


@dataclass(frozen=True)
class _Account:
    name: str | None
    identity: tuple[str, str]
    target: tuple[str, Path]


def _accounts(running: dict[str, list[int]]) -> list[_Account]:
    home = engine.codex_main_home()
    root = engine.PROJECT_DIR / engine.CODEX.profiles_dirname
    profiles: dict[tuple[str, str], list[tuple[str, Path, bytes]]] = {}
    for profile in engine.list_profiles(root):
        try:
            path, data, identity = engine._read_profile_login(profile.name, root)
        except (OSError, RuntimeError, ValueError):
            continue
        profiles.setdefault(identity, []).append((profile.name, path, data))
    current = _main_identity()
    accounts = []
    for identity in dict.fromkeys((current, *profiles)):
        if identity is None:
            continue
        matches = profiles.get(identity, [])
        if any(name in running for name, _, _ in matches):
            continue
        if identity == current:
            label = engine._latest_codex_profile(matches)[0] if matches else "Main instance"
            accounts.append(_Account(None, identity, (label, home.parent)))
        else:
            name, path, _ = engine._latest_codex_profile(matches)
            accounts.append(_Account(name, identity, (name, path.parent.parent)))
    return accounts


def _main_identity() -> tuple[str, str] | None:
    try:
        return engine._codex_auth(engine.codex_main_home() / "auth.json")[1]
    except FileNotFoundError:
        return None


def _window(snapshot: usage.ProfileUsage, label: str) -> tuple[float, str] | None:
    return next(((min(100., max(0., used)), reset) for name, used, reset in snapshot.rows if name == label), None)


def _quota_resets(snapshot: usage.ProfileUsage, now: float) -> list[float]:
    return [now + seconds for _, _, reset in snapshot.rows
            if (seconds := usage._reset_seconds(reset, now=now)) is not None and seconds > 0]


def _blocked_until(snapshot: usage.ProfileUsage, now: float) -> float:
    exhausted = [usage._reset_seconds(reset, now=now) for _, used, reset in snapshot.rows if used >= 100]
    if exhausted:
        return now + max(seconds if seconds is not None and seconds > 0 else _QUOTA_POLL_SECONDS
                         for seconds in exhausted)
    if snapshot.rate_limited:
        return min(_quota_resets(snapshot, now), default=now + _QUOTA_POLL_SECONDS)
    return now


class _Rotation:
    def __init__(self, budget: int | None, report: Callable[[str], None],
                 progress: Callable[[Progress], None] | None = None, stop: Event | None = None,
                 quota_focus: Callable[[], bool] | None = None):
        if budget is not None and budget <= 0:
            raise ValueError("Enter a positive 5h quota budget.")
        self.budget = budget
        self.report = report
        self.on_progress = progress
        self.progress = Progress()
        self.stop = stop
        self.quota_focus = quota_focus
        self.spent = 0.0
        self.cooldown: dict[tuple[str, str], float] = {}

    def update(self, **fields) -> None:
        progress = replace(self.progress, **fields)
        if progress != self.progress:
            self.progress = progress
            if self.on_progress is not None:
                self.on_progress(progress)

    def check_stop(self) -> None:
        if self.stop is not None and self.stop.is_set():
            raise Stopped

    def fetch(self, targets: list[tuple[str, Path]]) -> list[usage.ProfileUsage]:
        def wait_for_focus() -> None:
            while not self.has_quota_focus():
                _watch_delay(self.stop)
            self.check_stop()

        phase = self.progress.phase
        if not self.has_quota_focus():
            self.set_phase("Bring the manager to the foreground to check quotas")
        wait_for_focus()
        self.set_phase(phase)
        options = {"check": wait_for_focus} if self.stop is not None or self.quota_focus is not None else {}
        result = usage.fetch_all(targets, engine.CODEX.key, **options)
        self.check_stop()
        return result

    def has_quota_focus(self) -> bool:
        return self.quota_focus is None or self.quota_focus()

    def set_phase(self, phase: str) -> None:
        self.update(phase=phase)

    def account_started(self, account: _Account, previous: tuple[str, str] | None) -> None:
        switched = previous is not None and previous != account.identity
        self.update(account=account.target[0], switches=self.progress.switches + switched, retry_at=None)

    def select(self, *, check: Callable[[], None]) -> tuple[_Account, usage.ProfileUsage] | None:
        while True:
            check()
            self.set_phase("Checking account quotas")
            running, _ = engine.running_instances(engine.CODEX)
            accounts = _accounts(running)
            if not accounts:
                return None
            snapshots = self.fetch([account.target for account in accounts])
            check()
            now = time.time()
            ready = []
            wake = []
            for account, snapshot in zip(accounts, snapshots):
                five = _window(snapshot, "5h")
                if not snapshot.ok or five is None:
                    if snapshot.temporary_error:
                        wake.append(now + _QUOTA_POLL_SECONDS)
                    continue
                until = max(self.cooldown.get(account.identity, now), _blocked_until(snapshot, now))
                if until > now:
                    wake.append(until)
                    continue
                weekly = _window(snapshot, "7d")
                rank = (five[0], weekly[0] if weekly else float("inf"), account.name is not None,
                        account.target[0].casefold())
                ready.append((rank, account, snapshot))
            if ready:
                _, account, snapshot = min(ready, key=lambda candidate: candidate[0])
                return account, snapshot
            if not wake:
                return None
            delay = max(1, min(wake) - now)
            minutes, seconds = divmod(int(delay), 60)
            self.report(f"No quota available. Checking again in {minutes}m {seconds}s…")
            deadline = time.monotonic() + delay
            self.update(retry_at=deadline, phase="Waiting for a quota reset")
            while (remaining := deadline - time.monotonic()) > 0:
                interval = min(remaining, 30)
                if self.stop is None:
                    time.sleep(interval)
                else:
                    self.stop.wait(interval)
                check()
            self.update(retry_at=None)

    def track(self, account: _Account, initial: usage.ProfileUsage) -> Callable[[bool], None]:
        previous = _window(initial, "5h")
        next_poll = time.monotonic() + _QUOTA_POLL_SECONDS

        def sample(limited: bool = False, *, final: bool = False) -> None:
            nonlocal previous, next_poll
            self.check_stop()
            if not limited and (not self.has_quota_focus() or (not final and time.monotonic() < next_poll)):
                return
            next_poll = time.monotonic() + _QUOTA_POLL_SECONDS
            if _main_identity() != account.identity:
                raise RuntimeError("The main Codex account changed during AFK.")
            main_target = (account.target[0], engine.codex_main_home().parent)
            snapshot, = self.fetch([main_target])
            current = _window(snapshot, "5h") if snapshot.ok else None
            now = time.time()
            if previous is None:
                # A first sample at the limit cannot show what the run spent.
                if not limited:
                    previous = current
            elif current is not None:
                old_used, old_reset = previous
                new_used, new_reset = current
                old_seconds = usage._reset_seconds(old_reset, now=now)
                if new_reset != old_reset and old_seconds is not None and old_seconds <= 0:
                    self.spent += new_used
                    previous = current
                elif new_used >= old_used:
                    self.spent += new_used - old_used
                    previous = current
                self.update(spent=self.spent)
            if limited:
                if self.budget is not None and (previous is None or current is None):
                    raise RuntimeError("Could not measure the 5h usage before switching. Check quotas and retry.")
                if self.budget is not None:
                    self.report(f"5h quota used this run: {self.spent:g}% / {self.budget}%.")
                until = _blocked_until(snapshot, now)
                if until <= now:
                    until = min(_quota_resets(snapshot, now), default=now + _QUOTA_POLL_SECONDS)
                self.cooldown[account.identity] = until

        return sample

    def budget_reached(self) -> str | None:
        if self.budget is not None and self.spent >= self.budget:
            return f"AFK quota budget reached ({self.spent:g}% of {self.budget}% · 5h)."
        return None

_DESKTOP_UI = r"""
$ErrorActionPreference = 'Stop'
$request = ConvertFrom-Json ([Console]::In.ReadToEnd())
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
$windows = @(Get-Process -Id @($request.pids) -ErrorAction SilentlyContinue |
    Where-Object { $_.MainWindowHandle -ne [IntPtr]::Zero })
if ($windows.Count -ne 1) { 'window'; return }
$root = [Windows.Automation.AutomationElement]::FromHandle($windows[0].MainWindowHandle)
$scope = [Windows.Automation.TreeScope]::Descendants
$all = [Windows.Automation.Condition]::TrueCondition
$elements = @($root.FindAll($scope, $all) | Where-Object { -not $_.Current.IsOffscreen })
$resumeLabel = '^(Resume goal|Reprendre l.objectif)$'
$pauseLabel = '^(Pause goal|Mettre (l.objectif )?en pause( l.objectif)?|Suspendre l.objectif)$'
$confirmationLabel = '^(Resume (paused )?goal|Reprendre l.objectif( (mis )?en pause)?)\s*[?？]$'

function Find-GoalButton($items, $label) {
    $items | Where-Object {
        $_.Current.ControlType -eq [Windows.Automation.ControlType]::Button -and
        $_.Current.IsEnabled -and -not $_.Current.IsOffscreen -and $_.Current.Name -match $label
    }
}
function Invoke-Button($button) {
    $pattern = $null
    if (-not $button.TryGetCurrentPattern([Windows.Automation.InvokePattern]::Pattern, [ref] $pattern)) {
        return $false
    }
    $pattern.Invoke()
    return $true
}

$knownChat = $false
foreach ($document in $elements) {
    if ($document.Current.ControlType -ne [Windows.Automation.ControlType]::Document -or
        $document.Current.AutomationId -ne 'RootWebArea') { continue }
    $value = $null
    if ($document.TryGetCurrentPattern([Windows.Automation.ValuePattern]::Pattern, [ref] $value) -and
        $value.Current.Value -match '/local/([0-9a-f-]{36})(?:[/?#]|$)') {
        if ($Matches[1] -ne $request.thread_id) { 'different-chat'; return }
        $knownChat = $true
    }
    if ($request.title -and ([string]$document.Current.Name).Trim() -ceq $request.title) { $knownChat = $true }
}

$goalChips = @($elements | Where-Object {
    $_.Current.ControlType -eq [Windows.Automation.ControlType]::Button -and
    $_.Current.IsEnabled -and $_.Current.ClassName -match '\bmin-h-token-button-composer\b' -and
    $request.objective -and @($_.FindAll($scope, $all) | Where-Object {
        $_.Current.ControlType -eq [Windows.Automation.ControlType]::Text -and
        (([string]$_.Current.Name).Trim() -replace '\s+', ' ') -ceq $request.objective
    }).Count -gt 0
})
$knownChat = $knownChat -or ($request.unique_objective -and $goalChips.Count -eq 1)
$headings = @($elements | Where-Object { $_.Current.Name -match $confirmationLabel })
if ($request.pause_goal -and $headings.Count -gt 0) { 'button'; return }
if ($headings.Count -gt 0) {
    $walker = [Windows.Automation.TreeWalker]::ControlViewWalker
    foreach ($heading in $headings) {
        $container = $heading
        while ($null -ne $container -and
            $container.Current.ControlType -ne [Windows.Automation.ControlType]::Document -and
            -not $container.Equals($root)) {
            $content = $container.FindAll($scope, $all)
            $resume = @(Find-GoalButton $content $resumeLabel)
            if ($resume.Count -gt 0) {
                if ($resume.Count -ne 1) { break }
                $matchingObjective = @($content | Where-Object {
                    $_.Current.ControlType -eq [Windows.Automation.ControlType]::Text -and
                    (([string]$_.Current.Name).Trim() -replace '\s+', ' ') -ceq $request.objective
                })
                if (($knownChat -or $request.unique_objective) -and $matchingObjective.Count -gt 0 -and
                    (Invoke-Button $resume[0])) { 'confirmed'; return }
                break
            }
            $container = $walker.GetParent($container)
        }
    }
    'confirmation-mismatch'
    return
}
if ($request.confirm_only) { 'confirmation-pending'; return }
if (-not $knownChat) { 'different-chat'; return }
$label = if ($request.pause_goal) { $pauseLabel } else { $resumeLabel }
$buttons = @(Find-GoalButton $elements $label)
if ($buttons.Count -eq 1 -and (Invoke-Button $buttons[0])) { 'invoked'; return }
if ($buttons.Count -eq 0 -and $goalChips.Count -eq 1 -and -not $request.menu_opened -and
    (Invoke-Button $goalChips[0])) { 'menu-opened'; return }
'button'
"""


def desktop_goal(thread_id: str) -> tuple[str, str, int] | None:
    database = engine.codex_main_home() / "goals_1.sqlite"
    if not database.is_file():
        return None
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as connection:
        return connection.execute(
            "SELECT goal_id, status, updated_at_ms FROM thread_goals WHERE thread_id = ?", (thread_id,),
        ).fetchone()


def new_test_goal(since_ms: int) -> tuple[str, str] | None:
    database = engine.codex_main_home() / "goals_1.sqlite"
    if not database.is_file():
        return None
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as connection:
        rows = connection.execute(
            "SELECT thread_id, goal_id FROM thread_goals WHERE created_at_ms >= ? LIMIT 2", (since_ms,),
        ).fetchall()
    if len(rows) > 1:
        raise ValueError("Multiple new goals found. Restart the test with one new goal.")
    return rows[0] if rows else None


def _resume_context(thread_id: str, goal_id: str) -> tuple[str, str, bool]:
    title = ""
    state = engine.codex_main_home() / "state_5.sqlite"
    if state.is_file():
        with closing(sqlite3.connect(state.as_uri() + "?mode=ro", uri=True)) as connection:
            row = connection.execute(
                "SELECT title FROM (SELECT id, trim(COALESCE(NULLIF(name, ''), title)) AS title, "
                "count(*) OVER (PARTITION BY trim(COALESCE(NULLIF(name, ''), title))) AS matches "
                "FROM threads WHERE archived = 0) WHERE id = ? AND matches = 1", (thread_id,),
            ).fetchone()
            title = row[0] if row else ""
    database = engine.codex_main_home() / "goals_1.sqlite"
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as connection:
        row = connection.execute(
            "SELECT objective FROM thread_goals WHERE thread_id = ? AND goal_id = ?", (thread_id, goal_id),
        ).fetchone()
        if row is None:
            return title, "", False
        objective = " ".join(row[0].split())
        others = connection.execute("SELECT objective FROM thread_goals WHERE thread_id != ?", (thread_id,))
        unique = bool(objective) and all(" ".join(other.split()) != objective for other, in others)
        return title, objective, unique


def _click_desktop_goal(pids: list[int], *, confirmation_only: bool, context: tuple[str, str, bool],
                        thread_id: str, menu_opened: bool = False, pause_goal: bool = False,
                        stop: Event | None = None) -> str:
    title, objective, unique = context
    payload = json.dumps(dict(pids=pids, confirm_only=confirmation_only, title=title, objective=objective,
                              unique_objective=unique, thread_id=thread_id, menu_opened=menu_opened,
                              pause_goal=pause_goal))
    encoded = base64.b64encode(_DESKTOP_UI.encode("utf-16-le")).decode("ascii")
    args = ["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded]
    if stop is None:
        try:
            result = subprocess.run(args, input=payload, capture_output=True, text=True, timeout=10,
                                    creationflags=engine.NO_WINDOW)
        except subprocess.TimeoutExpired:
            return "ui-timeout"
        return result.stdout.strip() if result.returncode == 0 else "ui-error"
    if stop.is_set():
        raise Stopped
    with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                          creationflags=engine.NO_WINDOW) as process:
        deadline = time.monotonic() + 10
        try:
            while not stop.is_set():
                try:
                    output, _ = process.communicate(input=payload, timeout=0.2)
                    if stop.is_set():
                        break
                    return output.strip() if process.returncode == 0 else "ui-error"
                except subprocess.TimeoutExpired:
                    payload = None
                    if time.monotonic() >= deadline:
                        return "ui-timeout"
            raise Stopped
        finally:
            if process.poll() is None:
                process.kill()


def _watch_delay(stop: Event | None) -> None:
    if stop is None:
        time.sleep(1)
    elif stop.wait(1):
        raise Stopped


def _pause_test_goal(thread_id: str, goal_id: str, exe: Path, check: Callable[[], None],
                     stop: Event | None) -> tuple[str, str, int]:
    check()
    context = _resume_context(thread_id, goal_id)
    engine.launch_default_slot(exe, codex_chat=thread_id)
    deadline = time.monotonic() + 15
    menu_opened = invoked = link_opened = False
    while True:
        check()
        goal = desktop_goal(thread_id)
        if goal is None or goal[0] != goal_id:
            raise RuntimeError("The test goal was removed or replaced.")
        if goal[1] in _RESUMABLE:
            return goal
        if goal[1] in _GOAL_STOP:
            raise RuntimeError(f"{_GOAL_STOP[goal[1]]} Create a longer goal for the test.")
        if time.monotonic() >= deadline:
            raise RuntimeError("Codex Desktop could not pause the test goal.")
        if not invoked and (pids := engine.default_slot_pids(engine.CODEX)):
            attempt = _click_desktop_goal(pids, confirmation_only=False, context=context, thread_id=thread_id,
                                          menu_opened=menu_opened, pause_goal=True, stop=stop)
            menu_opened |= attempt == "menu-opened"
            invoked = attempt == "invoked"
            if attempt == "different-chat" and not link_opened:
                os.startfile(f"codex://threads/{thread_id}")
                link_opened = True
                menu_opened = False
        _watch_delay(stop)


def _watch_desktop_goal(thread_id: str, previous: tuple[str, str, int], report: Callable[[str], None],
                        sample: Callable[[], None], *, phase: Callable[[str], None] | None = None,
                        stop: Event | None = None, test_switch: bool = False) -> str:
    pressed = ""
    resume_window = frozenset()
    waiting_for_resume = previous[1] != "active"
    context = _resume_context(thread_id, previous[0]) if waiting_for_resume else ("", "", False)
    deadline = time.monotonic() + 45
    seen_desktop = False
    attempt = ""
    link_opened = False
    menu_opened = False
    resume_revision = previous[2]
    if phase is not None:
        phase("Waiting for Resume goal in Desktop" if waiting_for_resume else "Goal active in Codex Desktop")
    while True:
        sample()
        goal = desktop_goal(thread_id)
        if goal is None or goal[0] != previous[0]:
            return "The selected goal was removed or replaced."
        _, status, updated = goal
        if waiting_for_resume and (status == "active" or (status == "complete" and pressed)):
            if test_switch and not pressed:
                return "The goal resumed before the test could invoke Resume goal."
            waiting_for_resume = False
            report("Goal resumed in Codex Desktop.")
            if test_switch:
                return TEST_PASSED
            if phase is not None:
                phase("Goal active in Codex Desktop")
        if status in _GOAL_STOP:
            return _GOAL_STOP[status]
        if status == _USAGE_LIMIT:
            if test_switch and pressed and updated > resume_revision:
                report("Goal resumed and hit the new account's usage limit.")
                return TEST_PASSED
            if not test_switch and (not waiting_for_resume or updated != previous[2]):
                return _USAGE_LIMIT
        if status == "paused" and not waiting_for_resume:
            return "Goal paused in Codex Desktop."
        pids = engine.default_slot_pids(engine.CODEX)
        if not pids and (seen_desktop or time.monotonic() >= deadline):
            return "Codex Desktop closed."
        seen_desktop |= bool(pids)
        if waiting_for_resume and pressed and frozenset(pids) != resume_window:
            return "Codex Desktop changed during goal resumption. Open the goal and try again."
        if waiting_for_resume and time.monotonic() >= deadline:
            return {
                "different-chat": "Could not verify the selected chat in Codex Desktop.",
                "confirmation-mismatch": "The Resume goal dialog did not match the saved objective.",
                "confirmation-pending": "The goal stayed inactive after Resume goal was invoked.",
                "confirmed": "Codex Desktop accepted Resume goal, but the goal did not start.",
                "ui-error": "Windows accessibility could not read Codex Desktop.",
                "ui-timeout": "Windows accessibility stopped responding.",
                "window": "The Codex Desktop window was unavailable.",
            }.get(attempt, "Resume goal button unavailable. Open the chat in Codex Desktop and press Resume goal.")
        if waiting_for_resume and pids and pressed != "confirmed":
            if not pressed:
                resume_revision = updated
            options = {"stop": stop} if stop is not None else {}
            if menu_opened:
                options["menu_opened"] = True
            attempt = _click_desktop_goal(pids, confirmation_only=bool(pressed), context=context,
                                          thread_id=thread_id, **options)
            if attempt in ("invoked", "confirmed"):
                pressed = attempt
                resume_window = frozenset(pids)
                if phase is not None:
                    phase("Confirming the goal" if pressed == "invoked" else "Waiting for the goal to start")
            if attempt == "confirmed":
                report("Resume confirmed in Codex Desktop.")
            elif attempt == "menu-opened":
                menu_opened = True
            elif attempt == "different-chat" and not link_opened:
                link_opened = True
                menu_opened = False
                try:
                    os.startfile(f"codex://threads/{thread_id}")
                except OSError:
                    report("Windows could not reopen the chat link.")
        _watch_delay(stop)


def run_desktop_goal(thread_id: str, report: Callable[[str], None], *,
                     budget: int | None = None, test_switch: bool = False, expected_goal_id: str | None = None,
                     progress: Callable[[Progress], None] | None = None, stop: Event | None = None,
                     quota_focus: Callable[[], bool] | None = None) -> str:
    """Continue a saved /goal in the visible Codex app across account changes."""
    if not engine.shared_codex_history(engine.CODEX):
        raise RuntimeError("Choose Shared history to run Codex AFK.")
    goal = desktop_goal(thread_id)
    if goal is None:
        raise RuntimeError("No /goal found. Start one in Codex Desktop first.")
    if expected_goal_id is not None and goal[0] != expected_goal_id:
        raise RuntimeError("The test goal was replaced.")
    if goal[1] in _GOAL_STOP:
        outcome = _GOAL_STOP[goal[1]]
        return f"{outcome} Create a longer goal for the test." if test_switch else outcome
    goal_id = goal[0]
    exe = engine.find_app_exe(app=engine.CODEX)
    if exe is None:
        raise RuntimeError("Codex desktop is not installed.")
    rotation = _Rotation(budget, report, progress=progress, stop=stop,
                         quota_focus=None if test_switch else quota_focus)
    current = _main_identity()
    if test_switch:
        if current is None:
            raise RuntimeError("Sign in to the main Codex account before testing the switch.")
        running, _ = engine.running_instances(engine.CODEX)
        candidates = [account for account in _accounts(running) if account.name is not None]
        if not candidates:
            return "Save a second signed-in Codex account and close its isolated window."
        rotation.set_phase("Checking quotas for the account switch")
        snapshots = rotation.fetch([account.target for account in candidates])
        now = time.time()
        test_account, _ = min(zip(candidates, snapshots), key=lambda candidate: (
            not (candidate[1].ok and candidate[1].rows and _blocked_until(candidate[1], now) <= now),
            not candidate[1].ok,
        ))

    def check_account() -> None:
        rotation.check_stop()
        if _main_identity() != current:
            raise RuntimeError("The main Codex account changed during AFK.")

    if test_switch and goal[1] not in _RESUMABLE:
        rotation.set_phase("Pausing the test goal before switching accounts")
        goal = _pause_test_goal(thread_id, goal_id, exe, check_account, stop)

    def check() -> None:
        check_account()
        latest_goal = desktop_goal(thread_id)
        if latest_goal is None or latest_goal[:2] != goal[:2]:
            raise RuntimeError("The goal changed while AFK was waiting. Check the open chat.")

    keep_active = bool(goal[1] == "active" and current is not None and engine.default_slot_pids(engine.CODEX))
    while True:
        rotation.check_stop()
        if test_switch:
            account = test_account
            report(f"Switching to {account.target[0]}…")
        elif keep_active:
            account = _Account(None, current, ("Main instance", engine.codex_main_home().parent))
            rotation.set_phase("Checking the current account")
            initial, = rotation.fetch([account.target])
        else:
            selection = rotation.select(check=check)
            if selection is None:
                return "No signed-in account with verified 5h quota is available."
            account, initial = selection

        if not test_switch:
            _report_account(account, initial, report)
        if keep_active:
            check_account()
        else:
            check()
        if account.name is None:
            rotation.set_phase("Opening the chat in Codex Desktop")
            engine.launch_default_slot(exe, codex_chat=thread_id)
        else:
            approved = frozenset(engine.default_slot_pids(engine.CODEX))
            check()
            rotation.set_phase("Switching the Codex Desktop account")

            def confirm_restart(live: frozenset[int]) -> bool:
                rotation.check_stop()
                return live == approved

            if not engine.launch_account(account.name, exe, codex_chat=thread_id,
                                         confirm_restart=confirm_restart):
                return "The main Codex window changed during the account switch."
        if _main_identity() != account.identity:
            return "Codex Desktop did not load the selected account."
        rotation.account_started(account, current)
        current = account.identity
        if test_switch:
            report("Account switched. Waiting for the same goal.")
        sample = check_account if test_switch else rotation.track(account, initial)
        outcome = _watch_desktop_goal(thread_id, goal, report, sample,
                                      phase=rotation.set_phase if progress is not None else None,
                                      stop=stop, test_switch=test_switch)
        keep_active = False
        rotation.check_stop()
        if test_switch:
            return outcome
        if outcome != _USAGE_LIMIT:
            if progress is not None and _main_identity() == current:
                rotation.set_phase("Checking final quota usage")
                sample(final=True)
            return outcome
        rotation.set_phase("Quota reached · checking usage before rotating")
        sample(True)
        if budget_message := rotation.budget_reached():
            return budget_message
        goal = desktop_goal(thread_id)
        if goal is None or goal[:2] != (goal_id, _USAGE_LIMIT):
            return "The goal changed before the account switch. Check the open chat."


def _report_account(account: _Account, snapshot: usage.ProfileUsage, report: Callable[[str], None]) -> None:
    remaining = []
    for label in ("5h", "7d"):
        if window := _window(snapshot, label):
            remaining.append(f"{label} {100 - window[0]:g}% left")
    quotas = f" ({', '.join(remaining)})" if remaining else ""
    report(f"Using {account.target[0]}{quotas}…")
