"""Resume a local /goal in Codex Desktop across saved accounts."""
from __future__ import annotations

import base64
import json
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
_QUOTA_POLL_SECONDS = 60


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
                 progress: Callable[[Progress], None] | None = None, stop: Event | None = None):
        if budget is not None and budget <= 0:
            raise ValueError("Enter a positive 5h quota budget.")
        self.budget = budget
        self.report = report
        self.on_progress = progress
        self.progress = Progress()
        self.stop = stop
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
        self.check_stop()
        options = {"check": self.check_stop} if self.stop is not None else {}
        result = usage.fetch_all(targets, engine.CODEX.key, **options)
        self.check_stop()
        return result

    def set_phase(self, phase: str) -> None:
        self.update(phase=phase)

    def account_started(self, account: _Account, previous: tuple[str, str] | None) -> None:
        switched = previous is not None and previous != account.identity
        self.update(account=account.target[0], switches=self.progress.switches + switched, retry_at=None)

    def select(self, *, excluded: tuple[str, str] | None = None,
               check: Callable[[], None]) -> tuple[_Account, usage.ProfileUsage] | None:
        while True:
            check()
            self.set_phase("Checking account quotas")
            running, _ = engine.running_instances(engine.CODEX)
            accounts = [account for account in _accounts(running) if account.identity != excluded]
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
            if excluded is not None or not wake:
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
            if not limited and not final and time.monotonic() < next_poll:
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
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
$windows = @(Get-Process -Id @($request.pids) -ErrorAction SilentlyContinue |
    Where-Object { $_.MainWindowHandle -ne [IntPtr]::Zero })
if ($windows.Count -ne 1) { return }
$root = [Windows.Automation.AutomationElement]::FromHandle($windows[0].MainWindowHandle)
$scope = [Windows.Automation.TreeScope]::Descendants
$elements = @($root.FindAll($scope, [Windows.Automation.Condition]::TrueCondition) |
    Where-Object { -not $_.Current.IsOffscreen })
$buttons = @($elements | Where-Object {
    $_.Current.ControlType -eq [Windows.Automation.ControlType]::Button -and $_.Current.IsEnabled
})
function Invoke-Button($button) {
    $pattern = $null
    if (-not $button.TryGetCurrentPattern([Windows.Automation.InvokePattern]::Pattern, [ref] $pattern)) {
        return $false
    }
    $pattern.Invoke()
    return $true
}
function Confirm-Thread($content) {
    foreach ($document in $elements) {
        if ($document.Current.ControlType -ne [Windows.Automation.ControlType]::Document -or
            $document.Current.AutomationId -ne 'RootWebArea') { continue }
        $documentValue = $null
        if ($document.TryGetCurrentPattern([Windows.Automation.ValuePattern]::Pattern, [ref] $documentValue)) {
            $url = $documentValue.Current.Value
        } elseif ($document.TryGetCurrentPattern([Windows.Automation.LegacyIAccessiblePattern]::Pattern, [ref] $documentValue)) {
            $url = $documentValue.Current.Value
        } else { continue }
        if ($url -match '/local/') {
            $thread = [regex]::Escape($request.thread_id)
            return $url -match "/local/$thread(?:[/?#]|`$)"
        }
    }
    if ($request.confirm_only) { return $true }
    if (-not $request.title) { return $false }
    if ($root.Current.Name -ceq $request.title) { return $true }
    $bounds = $content.Current.BoundingRectangle
    $top = $root.Current.BoundingRectangle.Top
    $composers = @($elements | Where-Object {
        $_.Current.ControlType -eq [Windows.Automation.ControlType]::Edit -and
        $_.Current.BoundingRectangle.Top -ge ($bounds.Top - 180)
    })
    if ($composers.Count -ne 1) { return $false }
    $left = $composers[0].Current.BoundingRectangle.Left
    $headers = @($elements | Where-Object {
        $rect = $_.Current.BoundingRectangle
        $_.Current.Name.Trim() -ceq $request.title -and
        $rect.Left -ge ($left - 48) -and $rect.Top -lt [Math]::Min($bounds.Top, $top + 140)
    })
    return $headers.Count -gt 0
}
$confirmation = @($elements | Where-Object {
    $_.Current.Name -match '^(Resume (paused )?goal|Reprendre l.objectif( en pause)?)\s*\?$'
}).Count -gt 0
if ($request.confirm_only -and -not $confirmation) { return }
$resume = @($buttons | Where-Object { $_.Current.Name -match '^(Resume goal|Reprendre l.objectif)$' })
if ($resume.Count -eq 1 -and (Confirm-Thread $resume[0]) -and (Invoke-Button $resume[0])) {
    if ($confirmation) { 'confirmed' } else { 'invoked' }
}
"""


def desktop_goal(thread_id: str) -> tuple[str, str, int] | None:
    database = engine.codex_main_home() / "goals_1.sqlite"
    if not database.is_file():
        return None
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as connection:
        return connection.execute(
            "SELECT goal_id, status, updated_at_ms FROM thread_goals WHERE thread_id = ?", (thread_id,),
        ).fetchone()


def _desktop_title(thread_id: str) -> str:
    database = engine.codex_main_home() / "state_5.sqlite"
    if not database.is_file():
        return ""
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as connection:
        row = connection.execute(
            "SELECT title FROM (SELECT id, trim(COALESCE(NULLIF(name, ''), title)) AS title, "
            "count(*) OVER (PARTITION BY trim(COALESCE(NULLIF(name, ''), title))) AS matches "
            "FROM threads WHERE archived = 0) WHERE id = ? AND matches = 1", (thread_id,),
        ).fetchone()
    return row[0] if row else ""


def _click_desktop_resume(pids: list[int], *, confirmation_only: bool, title: str, thread_id: str,
                          stop: Event | None = None) -> str:
    payload = json.dumps(dict(pids=pids, confirm_only=confirmation_only, title=title, thread_id=thread_id))
    command = "$request = ConvertFrom-Json @'\n" + payload + "\n'@\n" + _DESKTOP_UI
    encoded = base64.b64encode(command.encode("utf-16-le")).decode("ascii")
    args = ["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded]
    if stop is None:
        try:
            result = subprocess.run(args, capture_output=True, text=True, timeout=10, creationflags=engine.NO_WINDOW)
        except subprocess.TimeoutExpired:
            return ""
        return result.stdout.strip() if result.returncode == 0 else ""
    if stop.is_set():
        raise Stopped
    with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                          creationflags=engine.NO_WINDOW) as process:
        deadline = time.monotonic() + 10
        try:
            while not stop.is_set():
                try:
                    output, _ = process.communicate(timeout=0.2)
                    if stop.is_set():
                        break
                    return output.strip() if process.returncode == 0 else ""
                except subprocess.TimeoutExpired:
                    if time.monotonic() >= deadline:
                        return ""
            raise Stopped
        finally:
            if process.poll() is None:
                process.kill()


def _watch_delay(stop: Event | None) -> None:
    if stop is None:
        time.sleep(1)
    elif stop.wait(1):
        raise Stopped


def _watch_desktop_goal(thread_id: str, previous: tuple[str, str, int], report: Callable[[str], None],
                        sample: Callable[[], None], *, phase: Callable[[str], None] | None = None,
                        stop: Event | None = None) -> str:
    title = _desktop_title(thread_id)
    pressed = ""
    resume_window = frozenset()
    waiting_for_resume = previous[1] != "active"
    deadline = time.monotonic() + 45
    seen_desktop = False
    if phase is not None:
        phase("Waiting for Resume goal in Desktop" if waiting_for_resume else "Goal active in Codex Desktop")
    while True:
        sample()
        goal = desktop_goal(thread_id)
        if goal is None or goal[0] != previous[0]:
            return "The selected goal was removed or replaced."
        _, status, updated = goal
        if status in _GOAL_STOP:
            return _GOAL_STOP[status]
        if status == "active" and waiting_for_resume:
            waiting_for_resume = False
            report("Goal resumed in Codex Desktop.")
            if phase is not None:
                phase("Goal active in Codex Desktop")
        if status == _USAGE_LIMIT and (not waiting_for_resume or updated != previous[2]):
            return _USAGE_LIMIT
        if status == "paused" and not waiting_for_resume:
            return "Goal paused in Codex Desktop."
        pids = engine.default_slot_pids(engine.CODEX)
        if not pids and (seen_desktop or time.monotonic() >= deadline):
            return "Codex Desktop closed."
        seen_desktop |= bool(pids)
        if waiting_for_resume and pressed and frozenset(pids) != resume_window:
            return "Codex Desktop changed during goal resumption. Open the goal and try again."
        if waiting_for_resume and pids and pressed != "confirmed":
            options = {"stop": stop} if stop is not None else {}
            pressed = _click_desktop_resume(pids, confirmation_only=bool(pressed), title=title,
                                            thread_id=thread_id, **options) or pressed
            if pressed:
                resume_window = frozenset(pids)
                if phase is not None:
                    phase("Resume requested · waiting for Desktop")
        if waiting_for_resume and time.monotonic() >= deadline:
            return "Resume goal button unavailable. Open the chat in Codex Desktop and press Resume goal."
        _watch_delay(stop)


def run_desktop_goal(thread_id: str, report: Callable[[str], None], *,
                     budget: int | None = None, test_switch: bool = False,
                     progress: Callable[[Progress], None] | None = None, stop: Event | None = None) -> str:
    """Continue a saved /goal in the visible Codex app across account changes."""
    if not engine.shared_codex_history(engine.CODEX):
        raise RuntimeError("Choose Shared history to run Codex AFK.")
    goal = desktop_goal(thread_id)
    if goal is None:
        raise RuntimeError("No /goal found. Start one in Codex Desktop first.")
    if test_switch and goal[1] != "paused":
        raise RuntimeError("Mets d’abord le /goal en pause dans Codex Desktop.")
    if goal[1] in _GOAL_STOP:
        return _GOAL_STOP[goal[1]]
    goal_id = goal[0]
    exe = engine.find_app_exe(app=engine.CODEX)
    if exe is None:
        raise RuntimeError("Codex desktop is not installed.")
    rotation = _Rotation(budget, report, progress=progress, stop=stop)
    current = _main_identity()
    if test_switch:
        if current is None:
            raise RuntimeError("Sign in to the main Codex account before testing the switch.")
        report("Limite d’usage simulée sur le premier compte.")

    def check_account() -> None:
        rotation.check_stop()
        if _main_identity() != current:
            raise RuntimeError("The main Codex account changed during AFK.")

    def check() -> None:
        check_account()
        latest_goal = desktop_goal(thread_id)
        if latest_goal is None or latest_goal[:2] != goal[:2]:
            raise RuntimeError("The goal changed while AFK was waiting. Check the open chat.")

    keep_active = bool(goal[1] == "active" and current is not None and engine.default_slot_pids(engine.CODEX))
    while True:
        rotation.check_stop()
        if keep_active:
            account = _Account(None, current, ("Main instance", engine.codex_main_home().parent))
            rotation.set_phase("Checking the current account")
            initial, = rotation.fetch([account.target])
        else:
            selection = rotation.select(excluded=current if test_switch else None, check=check)
            if selection is None:
                return "No signed-in account with verified 5h quota is available."
            account, initial = selection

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
        sample = rotation.track(account, initial)
        watch_options = {}
        if progress is not None:
            watch_options["phase"] = rotation.set_phase
        if stop is not None:
            watch_options["stop"] = stop
        rotation.check_stop()
        outcome = _watch_desktop_goal(thread_id, goal, report, sample, **watch_options)
        keep_active = False
        rotation.check_stop()
        if test_switch or outcome != _USAGE_LIMIT:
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
