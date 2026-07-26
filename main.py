import collections
import time
from typing import Any

from astrbot.api import FunctionTool, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star

AUTH_KV_KEY = "toolsetting_authorizations"
DURATION_KV_KEY = "toolsetting_durations"


class ToolSettingPlugin(Star):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context, config)
        self.config = config or {}

        self.warning_ratio = float(self.config.get("warning_threshold", 0.8))
        self.enable_auto_stop = bool(self.config.get("enable_auto_stop", True))

        self.auto_extend_timeout = bool(self.config.get("auto_extend_timeout", True))
        self.auto_extend_ratio = float(self.config.get("auto_extend_ratio", 1.5))
        self.auto_extend_slow_threshold = float(
            self.config.get("auto_extend_slow_threshold", 0.7)
        )
        self.max_auto_timeout = int(self.config.get("max_auto_timeout", 600))
        self.history_window = int(self.config.get("history_window", 10))

        self.auth_ttl = int(self.config.get("authorization_ttl", 600))
        self.max_authorized_retries = int(self.config.get("max_authorized_retries", 3))
        self.extra_tool_timeout = int(self.config.get("extra_tool_timeout", 120))
        self.timeout_warning_seconds = int(self.config.get("timeout_warning_seconds", 60))

        self.warning_ratio = min(max(self.warning_ratio, 0.0), 1.0)
        self.auto_extend_ratio = max(self.auto_extend_ratio, 1.0)
        self.auto_extend_slow_threshold = min(max(self.auto_extend_slow_threshold, 0.0), 1.0)
        self.max_auto_timeout = max(self.max_auto_timeout, 1)
        self.history_window = max(self.history_window, 1)
        self.auth_ttl = max(self.auth_ttl, 1)
        self.max_authorized_retries = max(self.max_authorized_retries, 1)
        self.extra_tool_timeout = max(self.extra_tool_timeout, 0)
        self.timeout_warning_seconds = max(self.timeout_warning_seconds, 1)

        self._step_counter: dict[str, int] = {}
        self._max_step_cache: dict[str, int] = {}
        self._warning_sent: dict[str, bool] = {}
        self._authorizations: dict[str, dict[str, Any]] = {}
        self._tool_start_times: dict[str, dict[str, float]] = {}
        self._tool_durations: dict[str, collections.deque[float]] = {}
        self._durations_dirty = False

    async def initialize(self) -> None:
        await self._load_authorizations()
        await self._load_tool_durations()
        logger.info("ToolSettingPlugin initialized")

    async def terminate(self) -> None:
        await self._save_authorizations()
        await self._save_tool_durations()
        logger.info("ToolSettingPlugin terminated")

    async def _load_authorizations(self) -> None:
        try:
            data = await self.get_kv_data(AUTH_KV_KEY, None)
            if isinstance(data, dict):
                now = time.time()
                for key, auth in list(data.items()):
                    if not isinstance(auth, dict):
                        continue
                    if now > auth.get("expires_at", 0) or auth.get("retries_left", 0) <= 0:
                        del data[key]
                self._authorizations = data
                if data:
                    logger.info(f"[ToolSetting] loaded {len(data)} authorizations")
        except Exception:
            pass

    async def _save_authorizations(self) -> None:
        try:
            now = time.time()
            clean = {
                k: v
                for k, v in self._authorizations.items()
                if now <= v.get("expires_at", 0) and v.get("retries_left", 0) > 0
            }
            await self.put_kv_data(AUTH_KV_KEY, clean if clean else None)
        except Exception:
            pass

    async def _load_tool_durations(self) -> None:
        try:
            data = await self.get_kv_data(DURATION_KV_KEY, None)
            if isinstance(data, dict):
                for tool_name, durations in data.items():
                    if isinstance(durations, list):
                        dq = collections.deque(maxlen=self.history_window)
                        for v in durations:
                            if isinstance(v, (int, float)):
                                dq.append(float(v))
                        if dq:
                            self._tool_durations[tool_name] = dq
                if self._tool_durations:
                    logger.info(
                        f"[ToolSetting] loaded durations for {len(self._tool_durations)} tools"
                    )
        except Exception:
            pass

    async def _save_tool_durations(self) -> None:
        if not self._durations_dirty:
            return
        try:
            data = {
                k: list(v) for k, v in self._tool_durations.items() if v
            }
            await self.put_kv_data(DURATION_KV_KEY, data if data else None)
            self._durations_dirty = False
        except Exception:
            pass

    def _get_session_key(self, event: AstrMessageEvent) -> str:
        return event.unified_msg_origin

    def _get_max_step(self) -> int:
        try:
            config = self.context.get_config()
            val = config.get("provider_settings", {}).get("max_agent_step", 30)
            if isinstance(val, bool):
                return 30
            return int(val)
        except Exception:
            return 30

    def _get_default_timeout(self) -> int:
        try:
            config = self.context.get_config()
            val = config.get("provider_settings", {}).get("tool_call_timeout", 120)
            if isinstance(val, bool):
                return 120
            return int(val)
        except Exception:
            return 120

    def _is_authorized(self, session_key: str) -> bool:
        auth = self._authorizations.get(session_key)
        if auth is None:
            return False
        if time.time() > auth.get("expires_at", 0):
            del self._authorizations[session_key]
            return False
        if auth.get("retries_left", 0) <= 0:
            del self._authorizations[session_key]
            return False
        return True

    def _consume_retry(self, session_key: str) -> None:
        auth = self._authorizations.get(session_key)
        if auth is None:
            return
        auth["retries_left"] = max(0, auth.get("retries_left", 0) - 1)
        if auth["retries_left"] <= 0:
            del self._authorizations[session_key]

    @staticmethod
    def _compute_p90(durations: list[float]) -> float:
        if not durations:
            return 0.0
        sorted_durations = sorted(durations)
        idx = int(len(sorted_durations) * 0.9)
        idx = min(idx, len(sorted_durations) - 1)
        return sorted_durations[idx]

    def _compute_auto_timeout(self, system_timeout: int) -> int:
        if not self.auto_extend_timeout:
            return system_timeout

        max_p90 = 0.0
        for durations in self._tool_durations.values():
            if durations:
                p90 = self._compute_p90(list(durations))
                if p90 > max_p90:
                    max_p90 = p90

        threshold = system_timeout * self.auto_extend_slow_threshold
        if max_p90 > threshold:
            needed = max(system_timeout, int(max_p90 * self.auto_extend_ratio))
            return min(needed, self.max_auto_timeout)

        return system_timeout

    @filter.on_agent_begin()
    async def on_agent_begin(self, event: AstrMessageEvent, run_context: Any):
        session_key = self._get_session_key(event)
        self._step_counter[session_key] = 0
        self._warning_sent[session_key] = False
        self._tool_start_times[session_key] = {}

        base_max = self._get_max_step()
        self._max_step_cache[session_key] = base_max

        system_timeout = self._get_default_timeout()
        auto_timeout = self._compute_auto_timeout(system_timeout)
        effective_timeout = auto_timeout if auto_timeout != system_timeout else system_timeout

        if self._is_authorized(session_key):
            effective_timeout = effective_timeout + self.extra_tool_timeout
            auth = self._authorizations[session_key]
            logger.info(
                f"[ToolSetting] session {session_key} authorized, "
                f"tool_call_timeout: {effective_timeout}s "
                f"(system={system_timeout}, auto={auto_timeout}, extra={self.extra_tool_timeout}), "
                f"max steps: {base_max}, "
                f"retries left: {auth.get('retries_left', 0)}"
            )
        elif auto_timeout != system_timeout:
            logger.info(
                f"[ToolSetting] session {session_key} auto-extended timeout, "
                f"tool_call_timeout: {system_timeout}s -> {auto_timeout}s, "
                f"max steps: {base_max}"
            )

        run_context.tool_call_timeout = effective_timeout

    @filter.on_using_llm_tool()
    async def on_using_llm_tool(
        self,
        event: AstrMessageEvent,
        tool: FunctionTool,
        tool_args: dict | None,
    ):
        session_key = self._get_session_key(event)
        max_step = self._max_step_cache.get(session_key, self._get_max_step())
        base_max = self._get_max_step()

        self._step_counter[session_key] = self._step_counter.get(session_key, 0) + 1
        current = self._step_counter[session_key]

        self._tool_start_times.setdefault(session_key, {})[tool.name] = time.time()

        is_authorized = self._is_authorized(session_key)
        warning_threshold = int(base_max * self.warning_ratio)

        if is_authorized:
            if (
                current >= warning_threshold
                and not self._warning_sent.get(session_key, False)
            ):
                self._warning_sent[session_key] = True
                try:
                    await event.send(
                        MessageChain().message(
                            f"⚠️ 工具调用次数接近系统上限 ({current}/{max_step})。\n"
                            f"当前会话已授权，本插件不会提前截停；但 AstrBot 原生上限仍会生效。\n"
                            f'如果本轮被系统总结，请继续发送"继续"。'
                        )
                    )
                except Exception:
                    pass
            return

        if (
            current >= warning_threshold
            and not self._warning_sent.get(session_key, False)
        ):
            self._warning_sent[session_key] = True
            remaining = max_step - current
            try:
                await event.send(
                    MessageChain().message(
                        f"⚠️ 工具调用次数接近上限 ({current}/{max_step})，"
                        f"剩余 {remaining} 次。\n"
                        f"如需继续多轮执行，请请求管理员使用 /toolauthorize 授权。\n"
                        f"会话 ID: {session_key}"
                    )
                )
            except Exception:
                pass

        if self.enable_auto_stop and current >= max_step - 1:
            logger.info(
                f"[ToolSetting] session {session_key} "
                f"reached limit ({current}/{max_step}), stopping agent"
            )
            event.set_extra("agent_stop_requested", True)
            try:
                await event.send(
                    MessageChain().message(
                        f"🛑 工具调用次数已达上限 ({current}/{max_step})。\n"
                        f'请管理员使用 /toolauthorize {session_key} 授权后发送"继续"。\n'
                        f"也可使用 /toolstatus 查看当前状态。"
                    )
                )
            except Exception:
                pass

    @filter.on_llm_tool_respond()
    async def on_llm_tool_respond(
        self,
        event: AstrMessageEvent,
        tool: FunctionTool,
        tool_args: dict | None,
        tool_result: Any,
    ):
        session_key = self._get_session_key(event)
        start_times = self._tool_start_times.get(session_key, {})
        start_time = start_times.get(tool.name)
        if start_time is None:
            return

        duration = time.time() - start_time
        del start_times[tool.name]

        durations = self._tool_durations.setdefault(
            tool.name, collections.deque(maxlen=self.history_window)
        )
        durations.append(duration)
        self._durations_dirty = True

        if duration >= self.timeout_warning_seconds:
            default_timeout = self._get_default_timeout()
            auto_timeout = self._compute_auto_timeout(default_timeout)
            msg = (
                f"⏱ 工具 {tool.name} 执行耗时 {duration:.1f} 秒 "
                f"(系统超时: {default_timeout}s"
            )
            if auto_timeout != default_timeout:
                msg += f"，下次自动延长至 {auto_timeout}s"
            msg += ")。"
            if self._is_authorized(session_key):
                msg += f"\n授权叠加后超时: {auto_timeout + self.extra_tool_timeout}s"
            else:
                msg += (
                    f"\n单次超时无需管理员，插件会自动根据耗时历史调整。"
                    f"管理员授权可额外叠加 {self.extra_tool_timeout}s。"
                )
            try:
                await event.send(MessageChain().message(msg))
            except Exception:
                pass

    @filter.on_agent_done()
    async def on_agent_done(
        self,
        event: AstrMessageEvent,
        run_context: Any,
        response: Any,
    ):
        session_key = self._get_session_key(event)
        if session_key in self._step_counter:
            if self._is_authorized(session_key):
                self._consume_retry(session_key)
            del self._step_counter[session_key]
        self._max_step_cache.pop(session_key, None)
        self._warning_sent.pop(session_key, None)
        self._tool_start_times.pop(session_key, None)

        if self._durations_dirty:
            await self._save_tool_durations()

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("toolauthorize")
    async def cmd_toolauthorize(self, event: AstrMessageEvent):
        """管理员授权工具调用扩展
        用法: /toolauthorize [session_id]
        - 不带参数: 授权当前会话
        - 带参数: 授权指定会话 ID
        """
        parts = event.message_str.strip().split()
        target_session = (
            parts[1].strip() if len(parts) > 1 else self._get_session_key(event)
        )

        if not target_session:
            yield event.plain_result("无法确定目标会话。")
            return

        expires_at = time.time() + self.auth_ttl
        existing = self._authorizations.get(target_session)
        self._authorizations[target_session] = {
            "expires_at": expires_at,
            "retries_left": self.max_authorized_retries,
            "authorized_by": event.get_sender_id(),
            "authorized_at": time.time(),
        }
        await self._save_authorizations()

        default_timeout = self._get_default_timeout()
        auto_timeout = self._compute_auto_timeout(default_timeout)
        timeout_info = f"{default_timeout}s"
        if auto_timeout != default_timeout:
            timeout_info += f" → 自动延长 {auto_timeout}s"
        timeout_info += f" → 授权叠加 {auto_timeout + self.extra_tool_timeout}s"

        yield event.plain_result(
            f"{'🔄 已更新' if existing else '✅ 已授权'}会话 {target_session} 的工具调用扩展。\n"
            f"工具调用次数: 不突破 AstrBot 单轮系统上限；授权期内插件不提前截停，可多轮继续。\n"
            f"单次超时: {timeout_info}\n"
            f"重试次数: {self.max_authorized_retries}\n"
            f"有效期: {self.auth_ttl} 秒"
        )

    @filter.command("toolstatus")
    async def cmd_toolstatus(self, event: AstrMessageEvent):
        """查看当前会话的工具调用状态"""
        session_key = self._get_session_key(event)
        max_step = self._get_max_step()
        current = self._step_counter.get(session_key, 0)
        default_timeout = self._get_default_timeout()
        auto_timeout = self._compute_auto_timeout(default_timeout)

        lines = [
            "📊 工具调用状态",
            f"会话 ID: {session_key}",
            f"当前调用次数: {current}",
            f"系统次数上限: {max_step}",
            f"系统单次超时: {default_timeout}s",
            f"警告阈值: {int(max_step * self.warning_ratio)}",
        ]

        if self.auto_extend_timeout and auto_timeout != default_timeout:
            lines.append(f"自动延长后超时: {auto_timeout}s")
        elif self.auto_extend_timeout:
            lines.append("自动延长: 暂未触发（工具耗时正常）")

        auth = self._authorizations.get(session_key)
        if (
            auth
            and time.time() <= auth.get("expires_at", 0)
            and auth.get("retries_left", 0) > 0
        ):
            remaining = max(0, int(auth.get("expires_at", 0) - time.time()))
            effective_timeout = auto_timeout + self.extra_tool_timeout
            lines.append("🔓 授权状态: 已授权")
            lines.append(f"剩余重试: {auth.get('retries_left', 0)}")
            lines.append(f"剩余有效时间: {remaining}s")
            lines.append(f"授权后单次超时: {effective_timeout}s")
        else:
            lines.append("🔒 授权状态: 未授权")

        if self._tool_durations:
            lines.append("")
            lines.append("📈 工具耗时统计 (P90) [持久化]:")
            for tool_name, durations in sorted(self._tool_durations.items()):
                if durations:
                    p90 = self._compute_p90(list(durations))
                    lines.append(f"  {tool_name}: {p90:.1f}s (最近 {len(durations)} 次)")

        yield event.plain_result("\n".join(lines))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("toolrevoke")
    async def cmd_toolrevoke(self, event: AstrMessageEvent):
        """撤销会话的工具调用授权
        用法: /toolrevoke [session_id]
        """
        parts = event.message_str.strip().split()
        target_session = (
            parts[1].strip() if len(parts) > 1 else self._get_session_key(event)
        )

        if target_session in self._authorizations:
            del self._authorizations[target_session]
            await self._save_authorizations()
            yield event.plain_result(f"✅ 已撤销会话 {target_session} 的授权。")
        else:
            yield event.plain_result(f"会话 {target_session} 没有有效的授权。")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("toolauthorizations")
    async def cmd_list_authorizations(self, event: AstrMessageEvent):
        """列出所有当前有效的授权"""
        now = time.time()
        expired = []
        for key, auth in self._authorizations.items():
            if now > auth.get("expires_at", 0) or auth.get("retries_left", 0) <= 0:
                expired.append(key)
        for key in expired:
            self._authorizations.pop(key, None)

        if not self._authorizations:
            yield event.plain_result("当前没有有效的授权。")
            return

        lines = ["📋 当前有效授权 [持久化]:"]
        for key, auth in self._authorizations.items():
            remaining_time = max(0, int(auth.get("expires_at", 0) - now))
            lines.append(
                f"  - {key}: 剩余重试 {auth.get('retries_left', 0)} 次, "
                f"剩余 {remaining_time}s"
            )

        yield event.plain_result("\n".join(lines))