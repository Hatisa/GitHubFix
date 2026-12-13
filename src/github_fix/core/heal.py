from __future__ import annotations

import datetime as _dt
import json
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Callable

from .hosts import is_admin, read_hosts
from .paths import data_dir
from .probe import probe_ip


# github.com 必须可用；其余核心域名只作为健康度的参考。
HEALTH_CORE = ("github.com", "api.github.com", "codeload.github.com", "raw.githubusercontent.com")
SSH_HOST = "ssh.github.com"
# 单个边缘 IP 会时通时断：记住最近几轮结果，连续抖动也当成失效处理。
HISTORY_LENGTH = 6
FLAKY_FAILURES = 2
# 抖动时整轮候选可能同时超时：重试一次，避免“修不动”
REPAIR_ATTEMPTS = 2
REPAIR_RETRY_DELAY = 8


@dataclass
class HostsHealth:
    """Result of checking the IPs currently written into our managed block."""

    checked_at: str
    managed: bool = False
    entries: dict[str, str] = field(default_factory=dict)
    reachable: list[str] = field(default_factory=list)
    dead: list[str] = field(default_factory=list)
    flaky: list[str] = field(default_factory=list)
    ok: bool = False
    detail: list[str] = field(default_factory=list)

    @property
    def stale(self) -> bool:
        """Managed block exists but github.com is dead: the exact failure users see."""
        return self.managed and "github.com" in self.dead

    def to_dict(self) -> dict:
        return {
            "checked_at": self.checked_at,
            "managed": self.managed,
            "entries": self.entries,
            "reachable": self.reachable,
            "dead": self.dead,
            "flaky": self.flaky,
            "ok": self.ok,
            "stale": self.stale,
            "detail": self.detail,
        }


@dataclass
class HealOutcome:
    checked: bool = False
    healthy: bool = False
    healed: bool = False
    message: str = ""
    health: HostsHealth | None = None
    report: object | None = None
    repair: object | None = None

    def to_dict(self) -> dict:
        return {
            "checked": self.checked,
            "healthy": self.healthy,
            "healed": self.healed,
            "message": self.message,
            "health": self.health.to_dict() if self.health else None,
        }


def _now() -> str:
    return _dt.datetime.now().astimezone().isoformat(timespec="seconds")


def _history_path():
    return data_dir() / "health-history.json"


def load_history() -> dict[str, list[int]]:
    """最近几轮每个域名的成功(1)/失败(0)记录。"""
    try:
        raw = json.loads(_history_path().read_text(encoding="utf-8"))
    except Exception:
        return {}
    history: dict[str, list[int]] = {}
    if isinstance(raw, dict):
        for key, value in raw.items():
            if isinstance(value, list):
                history[str(key)] = [int(v) for v in value if isinstance(v, (int, float))][-HISTORY_LENGTH:]
    return history


def save_history(history: dict[str, list[int]]) -> None:
    try:
        _history_path().write_text(json.dumps(history, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def reset_history(entries: dict[str, str]) -> None:
    """重新写入某域名的 IP 后忘记旧历史，避免刚修好又被判成抖动。"""
    if not isinstance(entries, dict) or not entries:
        return
    history = load_history()
    for host in entries:
        history.pop(host, None)
    save_history(history)


def flaky_domains(history: dict[str, list[int]], checked: dict[str, bool]) -> list[str]:
    """当前可用、但最近几轮反复失效的域名（例如某条边缘线路时通时断）。"""
    flaky = []
    for host, ok in checked.items():
        failures = history.get(host, []).count(0)
        if ok and failures >= FLAKY_FAILURES:
            flaky.append(host)
    return sorted(flaky)


def check_hosts_health(
    *,
    timeout: float = 4.0,
    progress: Callable[[str], None] | None = None,
) -> HostsHealth:
    """Probe the IPs written in the managed block, bypassing DNS.

    This is the cheap watchdog used between repairs: one TCP + TLS + HTTP round
    per written domain, no candidate sweeping.
    """
    health = HostsHealth(checked_at=_now())
    try:
        snapshot = read_hosts()
    except Exception as exc:
        health.detail.append(f"读取 hosts 失败: {exc}")
        return health

    health.managed = snapshot.managed_count > 0
    if not health.managed:
        health.detail.append("hosts 中没有 GitHubFix 管理的配置块。")
        return health

    entries = {
        host: ips[0]
        for host, ips in snapshot.entries.items()
        if ips and host != SSH_HOST
    }
    health.entries = entries
    if not entries:
        health.detail.append("托管配置块为空。")
        return health

    if progress:
        progress(f"检查 hosts 中 {len(entries)} 条记录的连通性…")

    with ThreadPoolExecutor(max_workers=min(5, len(entries))) as pool:
        futures = {pool.submit(probe_ip, host, ip, timeout=timeout): host for host, ip in entries.items()}
        for future in as_completed(futures):
            host = futures[future]
            try:
                result = future.result()
                ok = bool(result.ok)
                error = result.error
                status = result.status
            except Exception as exc:  # pragma: no cover - defensive
                ok, error, status = False, str(exc), None
            if ok:
                health.reachable.append(host)
                health.detail.append(f"{host} → {entries[host]}  可用 (HTTP {status})")
            else:
                health.dead.append(host)
                health.detail.append(f"{host} → {entries[host]}  失效（{error or '不可达'}）")

    health.reachable.sort()
    health.dead.sort()

    history = load_history()
    for host in entries:
        samples = history.setdefault(host, [])
        samples.append(1 if host in health.reachable else 0)
        history[host] = samples[-HISTORY_LENGTH:]
    save_history(history)
    health.flaky = flaky_domains(history, {host: host in health.reachable for host in entries})

    health.ok = bool(health.reachable) and "github.com" in health.reachable
    if health.flaky:
        health.detail.append("最近几轮反复失效: " + "、".join(health.flaky))
    core_alive = [host for host in HEALTH_CORE if host in health.reachable]
    health.detail.append(f"核心域名可用 {len(core_alive)}/{len(HEALTH_CORE)}。")
    return health


def heal(
    *,
    progress: Callable[[str], None] | None = None,
    check_only: bool = False,
) -> HealOutcome:
    """Check the written IPs and re-repair them when they have gone stale."""
    def log(message: str) -> None:
        if progress:
            progress(message)

    health = check_hosts_health(progress=progress)
    # 抖动（最近几轮反复失败）也算不健康：单次检查恰好成功并不代表线路稳定。
    needs_repair = (not health.ok) or bool(health.flaky)
    outcome = HealOutcome(checked=True, healthy=not needs_repair, health=health)

    if not health.managed:
        outcome.message = "没有可修复的 hosts 配置，请先执行一键修复。"
        return outcome
    if not needs_repair:
        outcome.message = (
            f"hosts 正常：{len(health.reachable)} 个域名直连可用（{', '.join(health.reachable[:3])}…）。"
            if len(health.reachable) > 3
            else f"hosts 正常：{len(health.reachable)} 个域名直连可用。"
        )
        return outcome
    if check_only:
        if health.dead:
            outcome.message = "hosts 中以下域名已失效: " + ", ".join(health.dead)
        else:
            outcome.message = "hosts 中的 IP 近期反复失效（可能时通时断）: " + ", ".join(health.flaky)
        return outcome
    if not is_admin():
        outcome.message = "hosts 中的 IP 已失效或反复抖动，但修复需要管理员权限，请以管理员身份重新打开本程序。"
        return outcome

    log("hosts 中的 IP 已失效或反复抖动，重新测速并修复…")
    from .diagnostics import diagnose
    from .service import repair

    report = None
    result = None
    last_error = ""
    # 线路抖动时整轮候选可能同时超时；稍等再试一次，通常就能挑到可用 IP。
    for attempt in range(1, REPAIR_ATTEMPTS + 1):
        try:
            report = diagnose(progress=progress, include_mirrors=False, quick=True)
            result = repair(report, progress=progress)
        except Exception as exc:
            last_error = str(exc)
            result = None
        if result is not None and result.applied:
            break
        if attempt < REPAIR_ATTEMPTS:
            log(f"这一轮没有可用的 GitHub IP（{getattr(result, 'message', '') or last_error}），{REPAIR_RETRY_DELAY} 秒后重试…")
            time.sleep(REPAIR_RETRY_DELAY)

    if result is None:
        outcome.message = f"自动修复失败: {last_error}"
        return outcome

    outcome.report = report
    outcome.repair = result
    if result.applied:
        outcome.healed = True
        reset_history(getattr(result, "entries", {}) or {})
        outcome.health = check_hosts_health(progress=progress)
        outcome.healthy = outcome.health.ok and not outcome.health.flaky
        outcome.message = "已用最新可用 IP 重写 hosts。" + ("验证通过。" if outcome.healthy else "写入成功但验证仍未通过。")
    else:
        outcome.message = result.message
    return outcome


__all__ = [
    "FLAKY_FAILURES",
    "REPAIR_ATTEMPTS",
    "REPAIR_RETRY_DELAY",
    "HEALTH_CORE",
    "HISTORY_LENGTH",
    "HealOutcome",
    "HostsHealth",
    "check_hosts_health",
    "flaky_domains",
    "heal",
    "load_history",
    "reset_history",
    "save_history",
]
