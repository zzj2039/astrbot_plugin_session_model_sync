"""会话模型一致性守护（WebChat 跨设备）。

背景
----
AstrBot WebChat 前端把「每个会话用哪个服务商 / 模型」存在浏览器 localStorage
（``astrbot.chat.preferences`` → ``users.<用户名>.sessions.<会话>.provider``），
后端 ``platform_sessions`` 并没有 provider 字段。换设备、换域名、清缓存之后这条
选择就丢了，会话悄悄回落到默认服务商 —— 而换模型会让整段上下文重新算一遍，
之前攒的 prompt 缓存白烧。

设计（不覆盖前端选择，只做事后核对）
----------------------------------
1. 在 ``OnLLMRequestEvent`` 算出本次请求真正会用的 provider / model；
2. 与「该会话上一轮用过的模型」比对（基准存服务端，按 UMO，跨设备一致）；
3. 不一致 → 发一条说明气泡并阻断；不确认就一直拦（基准不动）；
4. 发 ``/confirm`` → 基准改成当前选择（之后都以它为准），并把被拦的那轮重跑一遍。

注入点
------
``providers.select_chat_provider()`` 只读 event extra ``selected_provider``
（``providers.py:36``），且跑在 ``OnLLMRequestEvent`` 派发之前，所以钩子里拿到的
provider 已是最终值，``req.model`` 也已是最终模型。

两个实现细节（都不能想当然）
----------------------------
* ``call_event_hook`` 不看 hook 返回值，只认 ``event.is_stopped()``
  （``context_utils.py:177``），所以阻断必须 ``event.stop_event()``。
* 阻断后 ``internal.py:163`` 会拿 ``turn.request_stop`` 撞上 None，必然抛一次
  AttributeError 并给前端发一条错误气泡；这里顺手把那条文案接管了，
  免得用户看到 ``'NoneType' object has no attribute 'request_stop'``。
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.message_components import Plain
from astrbot.api.star import Context, Star, register
from astrbot.api.web import json_response, request

try:  # 官方 API 取数据目录
    from astrbot.core.utils.astrbot_path import get_astrbot_data_path

    DATA_ROOT = Path(get_astrbot_data_path())
except Exception:  # pragma: no cover - 老版本兜底
    DATA_ROOT = Path(__file__).resolve().parents[2]

PLUGIN_NAME = "astrbot_plugin_session_model_sync"
STORE = DATA_ROOT / "plugin_data" / PLUGIN_NAME / "baselines.json"
# 「最后使用时间」写盘节流：内存每轮都刷新，落盘最多每 5 分钟一次
TOUCH_FLUSH_INTERVAL = 300.0


def _fmt_time(ts: float) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))
    except Exception:
        return "-"


def _provider_id(provider) -> str:
    cfg = getattr(provider, "provider_config", None) or {}
    return str(cfg.get("id") or "")


def _provider_model(provider) -> str:
    try:
        return str(provider.get_model() or "")
    except Exception:
        return ""


def _label(provider_id: str, model: str) -> str:
    return f"{provider_id} / {model}" if model else f"{provider_id}（默认模型）"


@register(
    PLUGIN_NAME,
    "Astar",
    "会话模型一致性守护：换模型先拦一下，/confirm 才放行，避免缓存白烧",
    "2.1.0",
)
class SessionModelGuard(Star):
    def __init__(self, context: Context, config: AstrBotConfig | None = None) -> None:
        super().__init__(context)
        self.context = context
        self.config = config or {}
        self._lock = asyncio.Lock()
        self._baselines: dict[str, dict] = {}
        # 被拦下的那一轮：umo -> {prompt, image_urls, provider_id, model, expires_at}
        self._pending: dict[str, dict] = {}
        self._cleanup_task: asyncio.Task | None = None
        self._last_touch_flush = 0.0
        self._load()
        self._register_page_api()

    # ------------------------------------------------------------------ 配置

    @property
    def enabled(self) -> bool:
        return bool(self.config.get("enabled", True))

    @property
    def block(self) -> bool:
        return bool(self.config.get("block", True))

    @property
    def compare_model(self) -> bool:
        return bool(self.config.get("compare_model", True))

    @property
    def platforms(self) -> set[str]:
        raw = self.config.get("platforms") or ["webchat"]
        if isinstance(raw, str):
            raw = raw.split(",")
        return {str(x).strip().lower() for x in raw if str(x).strip()}

    @property
    def retention_days(self) -> float:
        """基准保留天数；0 表示永不过期。"""
        try:
            days = float(self.config.get("retention_days", 7))
        except (TypeError, ValueError):
            days = 7.0
        return max(0.0, days)

    @property
    def retention_seconds(self) -> float:
        return self.retention_days * 86400

    @property
    def cleanup_interval(self) -> float:
        """后台清理间隔（秒）；0 表示关闭后台清理。"""
        try:
            minutes = float(self.config.get("cleanup_interval_minutes", 60))
        except (TypeError, ValueError):
            minutes = 60.0
        return max(0.0, minutes * 60)

    @property
    def pending_ttl(self) -> float:
        try:
            minutes = float(self.config.get("pending_ttl_minutes", 30))
        except (TypeError, ValueError):
            minutes = 30.0
        return max(60.0, minutes * 60.0)

    @property
    def end_frame(self) -> bool:
        """拦截后是否手动补 end 帧（前端一直转圈时再打开）。"""
        return bool(self.config.get("send_end_frame", False))

    # ------------------------------------------------------------------ 存储

    def _load(self) -> None:
        self._baselines = {}
        try:
            if not STORE.exists():
                return
            data = json.loads(STORE.read_text("utf-8"))
            sessions = data.get("sessions") if isinstance(data, dict) else None
            if isinstance(sessions, dict):
                self._baselines = {
                    str(k): v for k, v in sessions.items() if isinstance(v, dict)
                }
                logger.info(f"[{PLUGIN_NAME}] 已载入 {len(self._baselines)} 条会话模型基准")
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[{PLUGIN_NAME}] 读取基准失败，按空处理：{e}")
            self._baselines = {}

    async def _flush(self) -> None:
        async with self._lock:
            payload = {"version": 1, "sessions": self._baselines}
            try:
                STORE.parent.mkdir(parents=True, exist_ok=True)
                tmp = STORE.with_suffix(".json.tmp")
                tmp.write_text(
                    json.dumps(payload, ensure_ascii=False, indent=2), "utf-8"
                )
                tmp.replace(STORE)
            except Exception as e:  # noqa: BLE001
                logger.warning(f"[{PLUGIN_NAME}] 写入基准失败：{e}")

    async def _set_baseline(self, umo: str, provider_id: str, model: str) -> None:
        old = self._baselines.get(umo) or {}
        if old.get("provider_id") == provider_id and (old.get("model") or "") == model:
            return
        self._baselines[umo] = {
            "provider_id": provider_id,
            "model": model,
            "updated_at": time.time(),
        }
        logger.info(f"[{PLUGIN_NAME}] 基准更新 {umo} -> {_label(provider_id, model)}")
        await self._flush()

    async def _touch_baseline(self, record: dict) -> None:
        """记录「最后一次对话时间」：只改内存，写盘按 TOUCH_FLUSH_INTERVAL 节流。"""
        now = time.time()
        record["updated_at"] = now
        if now - self._last_touch_flush < TOUCH_FLUSH_INTERVAL:
            return
        self._last_touch_flush = now
        await self._flush()

    def _prune_pending(self) -> None:
        now = time.time()
        for key in [k for k, v in self._pending.items() if v.get("expires_at", 0) < now]:
            self._pending.pop(key, None)

    def _baseline_alive(self, record: dict) -> bool:
        """基准是否还在保留期内。超期就等于没有基准（厂商侧缓存同样过期了）。"""
        ttl = self.retention_seconds
        if ttl <= 0:
            return True
        return float(record.get("updated_at") or 0) >= time.time() - ttl

    async def _prune_expired(self) -> int:
        """清掉超过保留期的基准。"""
        ttl = self.retention_seconds
        if ttl <= 0:
            return 0
        deadline = time.time() - ttl
        removed = [
            umo
            for umo, record in self._baselines.items()
            if isinstance(record, dict)
            and float(record.get("updated_at") or 0) < deadline
        ]
        for umo in removed:
            self._baselines.pop(umo, None)
            self._pending.pop(umo, None)
        if removed:
            await self._flush()
            logger.info(
                f"[{PLUGIN_NAME}] 清理 {len(removed)} 条超过 {self.retention_days:g} 天的基准"
            )
        return len(removed)

    async def _fetch_session_map(self, session_ids: list[str]) -> dict | None:
        """session_id -> PlatformSession；读库失败返回 None，此时不做清理。"""
        if not session_ids:
            return {}
        try:
            found = await self.context.get_db().get_platform_sessions_by_ids(
                session_ids
            )
            return {str(item.session_id): item for item in found}
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[{PLUGIN_NAME}] 读取会话信息失败，本次跳过清理：{e}")
            return None

    async def _drop_orphans(self, session_map: dict) -> int:
        """删掉会话已不存在的基准。"""
        removed = 0
        for umo in list(self._baselines):
            if umo.rsplit("!", 1)[-1] not in session_map:
                self._baselines.pop(umo, None)
                self._pending.pop(umo, None)
                removed += 1
        if removed:
            await self._flush()
            logger.info(f"[{PLUGIN_NAME}] 清理 {removed} 条会话已删除的基准")
        return removed

    async def _cleanup_once(self) -> tuple[int, int]:
        expired = await self._prune_expired()
        session_map = await self._fetch_session_map(
            [umo.rsplit("!", 1)[-1] for umo in self._baselines]
        )
        orphaned = 0 if session_map is None else await self._drop_orphans(session_map)
        return expired, orphaned

    async def _cleanup_loop(self, interval: float) -> None:
        while True:
            await asyncio.sleep(interval)
            try:
                expired, orphaned = await self._cleanup_once()
                if expired or orphaned:
                    logger.info(
                        f"[{PLUGIN_NAME}] 后台清理：过期 {expired} 条，会话已删 {orphaned} 条"
                    )
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                logger.warning(f"[{PLUGIN_NAME}] 后台清理失败：{e}")

    # ------------------------------------------------------------- 生命周期

    async def initialize(self) -> None:
        """启动后台清理：过期与孤儿记录不必等人打开页面才处理。"""
        interval = self.cleanup_interval
        if interval <= 0:
            return
        if self._cleanup_task is None or self._cleanup_task.done():
            self._cleanup_task = asyncio.create_task(self._cleanup_loop(interval))
            logger.info(
                f"[{PLUGIN_NAME}] 后台清理已启动，每 {interval / 60:g} 分钟检查一次"
            )

    async def terminate(self) -> None:
        task, self._cleanup_task = self._cleanup_task, None
        if task is not None and not task.done():
            task.cancel()

    # ----------------------------------------------------------- 插件页面 API

    def _register_page_api(self) -> None:
        """给 WebUI 插件页面提供只读的基准列表。"""
        try:
            self.context.register_web_api(
                f"/{PLUGIN_NAME}/baselines",
                self._api_baselines,
                ["GET"],
                "会话模型基准列表",
            )
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[{PLUGIN_NAME}] 注册页面 API 失败：{e}")

    async def _api_baselines(self):
        """基准列表；带 prune=1 时顺带清掉会话已被删除的记录。"""
        self._prune_pending()
        expired = await self._prune_expired()
        prune = str(request.query.get("prune", "") or "").strip().lower() in (
            "1",
            "true",
            "yes",
        )

        session_map = await self._fetch_session_map(
            [umo.rsplit("!", 1)[-1] for umo in self._baselines]
        )
        pruned = 0
        if prune and session_map is not None:
            pruned = await self._drop_orphans(session_map)

        titles: dict[str, str] = {}
        for sid, item in (session_map or {}).items():
            name = str(item.display_name or "").strip()
            if name:
                titles[sid] = name

        rows = []
        for umo, record in self._baselines.items():
            if not isinstance(record, dict):
                continue
            pid = str(record.get("provider_id") or "")
            model = str(record.get("model") or "")
            provider = self.context.get_provider_by_id(pid) if pid else None
            tail = umo.rsplit(":", 1)[-1]
            parts = tail.split("!")
            updated = float(record.get("updated_at") or 0)
            rows.append(
                {
                    "umo": umo,
                    "platform": umo.split(":", 1)[0],
                    "username": parts[1] if len(parts) > 2 else "",
                    "session_id": parts[-1],
                    "provider_id": pid,
                    "model": model,
                    "effective_model": model
                    or (_provider_model(provider) if provider is not None else ""),
                    "provider_available": provider is not None,
                    "updated_at": updated,
                    "updated_at_text": _fmt_time(updated),
                    "pending": umo in self._pending,
                }
            )
        rows.sort(key=lambda r: r["updated_at"], reverse=True)

        # 会话标题兜底：重命名（display_name）已在上面拿到，这里补当前对话标题
        manager = getattr(self.context, "conversation_manager", None)
        for row in rows:
            if row["session_id"] in titles or manager is None:
                continue
            try:
                cid = await manager.get_curr_conversation_id(row["umo"])
                if not cid:
                    continue
                conversation = await manager.get_conversation(row["umo"], cid)
                title = str(getattr(conversation, "title", "") or "").strip()
                if title:
                    titles[row["session_id"]] = title
            except Exception:  # noqa: BLE001, S110
                continue

        for row in rows:
            row["title"] = titles.get(row["session_id"], "")

        return json_response(
            {
                "sessions": rows,
                "count": len(rows),
                "pending_count": sum(1 for r in rows if r["pending"]),
                "pruned": pruned,
                "expired": expired,
                "now": time.time(),
            }
        )

    # ------------------------------------------------- 本次请求真正用的是谁

    async def _resolve_actual(
        self, event: AstrMessageEvent, req
    ) -> tuple[str, str] | None:
        sel = event.get_extra("selected_provider")
        provider = None
        if isinstance(sel, str) and sel.strip():
            pid = sel.strip()
            provider = self.context.get_provider_by_id(pid)
        else:
            locale = event.get_extra("locale")
            provider = await self.context.get_using_provider_async(
                umo=event.unified_msg_origin,
                locale=locale if isinstance(locale, str) else "zh-CN",
            )
            pid = _provider_id(provider) if provider is not None else ""
        if not pid:
            return None

        model = ""
        req_model = getattr(req, "model", None)
        if isinstance(req_model, str) and req_model:
            model = req_model
        elif provider is not None:
            model = _provider_model(provider)
        return pid, model

    @staticmethod
    def _same_as_baseline(
        baseline: dict, actual: tuple[str, str], compare_model: bool
    ) -> bool:
        if str(baseline.get("provider_id") or "") != actual[0]:
            return False
        if not compare_model:
            return True
        old_model = str(baseline.get("model") or "")
        new_model = actual[1] or ""
        # 任一侧拿不到模型名时只认 provider，避免误拦（例如默认模型名不可读）
        if not old_model or not new_model:
            return True
        return old_model == new_model

    @staticmethod
    def _frontend_choice(event: AstrMessageEvent) -> tuple[str, str] | None:
        sel = event.get_extra("selected_provider")
        if not (isinstance(sel, str) and sel.strip()):
            return None
        model = event.get_extra("selected_model")
        return sel.strip(), model.strip() if isinstance(model, str) else ""

    # ------------------------------------------------------- 核心：核对并拦截

    @filter.on_llm_request()
    async def guard_session_model(self, event: AstrMessageEvent, req) -> None:
        if not self.enabled:
            return

        platform = str(event.get_platform_name() or "").lower()
        if platform not in self.platforms:
            return

        umo = event.unified_msg_origin
        actual = await self._resolve_actual(event, req)
        if actual is None:
            # 拿不到就交给核心自己的报错
            return

        # 带图时核心可能切到图像 provider（builder.py:200 会把 req.model 置 None），
        # 那属于内部逻辑，只比 provider 就够。
        compare_model = self.compare_model and not (
            getattr(req, "image_urls", None) or []
        )

        baseline = self._baselines.get(umo)
        if baseline is not None and not self._baseline_alive(baseline):
            # 超过保留期：厂商侧缓存也早没了，当作没有基准重新记
            self._baselines.pop(umo, None)
            baseline = None
            logger.info(
                f"[{PLUGIN_NAME}] {umo} 的基准超过 {self.retention_days:g} 天，按无基准处理"
            )

        if baseline is None:
            await self._set_baseline(umo, *actual)
            return

        if self._same_as_baseline(baseline, actual, compare_model):
            # 这轮真的用了基准模型：刷新「最后使用时间」（滑动窗口），节流写盘
            await self._touch_baseline(baseline)
            return

        # 记下被拦的这一轮，供 /confirm 重跑
        self._pending[umo] = {
            "prompt": getattr(req, "prompt", "") or "",
            "image_urls": list(getattr(req, "image_urls", None) or []),
            "provider_id": actual[0],
            "model": actual[1],
            "expires_at": time.time() + self.pending_ttl,
        }
        self._prune_pending()

        logger.info(
            f"[{PLUGIN_NAME}] 拦截 {umo}：基准 "
            f"{_label(str(baseline.get('provider_id') or ''), str(baseline.get('model') or ''))}"
            f" → 本次 {_label(*actual)}"
        )

        try:
            await self._notify_mismatch(event, baseline, actual)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[{PLUGIN_NAME}] 拦截提示发送失败：{e}")

        if not self.block:
            return

        if self.end_frame:
            try:
                await event.send(None)
            except Exception as e:  # noqa: BLE001
                logger.warning(f"[{PLUGIN_NAME}] end 帧发送失败：{e}")

        # 阻断后框架必然撞一次 turn 为 None，顺手接管那条错误文案
        event.set_extra("_llm_error_message", "已拦截：本次模型与该会话基准不一致。")
        event.set_extra("_llm_error_code", "agent_error")
        event.stop_event()

    async def _notify_mismatch(
        self,
        event: AstrMessageEvent,
        baseline: dict,
        actual: tuple[str, str],
    ) -> None:
        old_pid = str(baseline.get("provider_id") or "?")
        old_label = _label(old_pid, str(baseline.get("model") or ""))
        new_label = _label(*actual)
        lines = [
            ("这个会话上一轮用的模型和这次不一样，已经拦下来没发出去。")
            if self.block
            else ("这个会话上一轮用的模型和这次不一样（这次仍照常发送）。"),
            f"· 上一轮：{old_label}",
            f"· 这一次：{new_label}",
            "",
            "换模型会让这段上下文重新算一遍，之前攒的缓存就白烧了。",
            "",
            f"· 沿用旧模型：在界面上把模型切回「{old_pid}」再发一次",
        ]
        if self.block:
            lines.append(
                f"· 就是要换：发 /confirm —— 以后以 {new_label} 为准，"
                "并把刚才那条重新跑一遍"
            )
            ttl_min = max(1, int(self.pending_ttl // 60))
            lines.append(f"（/confirm 的有效期：{ttl_min} 分钟）")
        await event.send(MessageChain(chain=[Plain("\n".join(lines))]))

    # ------------------------------------------------ /confirm：确认换模型

    async def _current_conversation(self, umo: str):
        """取当前会话的 Conversation 对象；没有就建一个。"""
        manager = getattr(self.context, "conversation_manager", None)
        if manager is None:
            return None
        try:
            cid = await manager.get_curr_conversation_id(umo)
            if not cid:
                cid = await manager.new_conversation(umo)
            if not cid:
                return None
            return await manager.get_conversation(umo, cid, create_if_not_exists=True)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[{PLUGIN_NAME}] 获取当前会话失败：{e}")
            return None

    async def _confirm(self, event: AstrMessageEvent):
        umo = event.unified_msg_origin
        pending = self._pending.get(umo)

        # 优先用界面上当前的选法（用户最后的意图），没有才退回被拦时的选择
        choice = self._frontend_choice(event)
        if choice is None and pending is not None:
            choice = (
                str(pending.get("provider_id") or ""),
                str(pending.get("model") or ""),
            )
        if choice is None or not choice[0]:
            yield event.plain_result(
                "界面上没选模型（走的是默认服务商）。先在会话里选一个模型，再发 /confirm。"
            )
            return

        pid, model = choice
        if self.context.get_provider_by_id(pid) is None:
            yield event.plain_result(f"服务商 {pid} 已经不可用了，请重新选择模型。")
            return

        await self._set_baseline(umo, pid, model)
        self._pending.pop(umo, None)

        expired = pending is None or pending.get("expires_at", 0) < time.time()
        if expired:
            yield event.plain_result(
                f"已把本会话的基准改成 {_label(pid, model)}。"
                "刚才那轮的内容已经过期，重发一次就行。"
            )
            return

        prompt = str(pending.get("prompt") or "")
        image_urls = [u for u in (pending.get("image_urls") or []) if isinstance(u, str)]
        if not prompt and not image_urls:
            yield event.plain_result(
                f"已把本会话的基准改成 {_label(pid, model)}，那轮没有可重放的内容，请重发一次。"
            )
            return

        # 让这轮也用新模型，并且不会再被自己的核对拦住
        event.set_extra("selected_provider", pid)
        if model:
            event.set_extra("selected_model", model)

        # 显式请求（request_llm）在 main_session 里会跳过「绑定当前会话」的分支：
        # 不传 conversation 的话这轮历史不会落库（save_agent_history 直接 False），
        # 还会把 follow-up 回执判成「未消费」—— 中途插话在回合结束后被重放一遍。
        conversation = await self._current_conversation(umo)
        if conversation is None:
            yield event.plain_result(
                "找不到当前会话的对话记录，没法重放。请直接重发那条消息。"
            )
            return

        logger.info(f"[{PLUGIN_NAME}] /confirm 放行 {umo} -> {_label(pid, model)}")
        request = event.request_llm(
            prompt=prompt, image_urls=image_urls, conversation=conversation
        )
        # 显式请求不会被 request.py 的 selected_model 分支覆盖，这里自己钉上模型
        if model:
            request.model = model
        yield request

    @filter.command("confirm")
    async def confirm_command(self, event: AstrMessageEvent):
        """确认换模型：基准改成当前选择，并重跑被拦下的那轮。"""
        async for result in self._confirm(event):
            yield result

    @filter.command("确认")
    async def confirm_command_cn(self, event: AstrMessageEvent):
        """确认换模型（中文别名）。"""
        async for result in self._confirm(event):
            yield result

    # ------------------------------------------------------------- /模型 命令

    def _describe(self, umo: str) -> str:
        session_id = umo.rsplit("!", 1)[-1]
        baseline = self._baselines.get(umo)
        lines = [f"会话：{session_id}"]
        if baseline:
            lines.append(
                "基准模型："
                + _label(
                    str(baseline.get("provider_id") or "?"),
                    str(baseline.get("model") or ""),
                )
            )
            lines.append(
                f"更新时间：{_fmt_time(float(baseline.get('updated_at') or 0))}"
            )
        else:
            lines.append("还没有基准，下一条消息会被记为基准。")
        lines.append("")
        lines.append(
            "用法：/模型 列表 | /模型 换（用界面当前选择） | /模型 默认（清除）"
        )
        return "\n".join(lines)

    async def _model_command(self, event: AstrMessageEvent, raw: str):
        tokens = [t for t in (raw or "").strip().split() if t]
        if tokens and tokens[0].lstrip("/").lower() in ("model", "模型"):
            tokens = tokens[1:]

        umo = event.unified_msg_origin
        if not tokens:
            yield event.plain_result(self._describe(umo))
            return

        head = tokens[0].lower()

        if head in ("list", "ls", "列表", "服务商"):
            current = str((self._baselines.get(umo) or {}).get("provider_id") or "")
            lines = ["可用服务商" + ("（★ 是当前基准）" if current else "") + "："]
            for provider in self.context.get_all_providers():
                pid = _provider_id(provider) or "?"
                mark = "★ " if pid == current else "· "
                lines.append(f"{mark}{pid}　{_provider_model(provider) or '-'}")
            if len(lines) == 1:
                lines.append("（没有可用的服务商）")
            yield event.plain_result("\n".join(lines))
            return

        if head in ("default", "clear", "reset", "默认", "清除", "重置"):
            if self._baselines.pop(umo, None) is not None:
                await self._flush()
                yield event.plain_result("已清除本会话的基准，下一条消息会被记为新的基准。")
            else:
                yield event.plain_result("本会话本来就没有基准。")
            return

        if head in ("换", "切换", "switch", "use"):
            choice = self._frontend_choice(event)
            if choice is None:
                yield event.plain_result(
                    "界面上没选模型（走的是默认服务商），先在会话里选一个模型再发这条命令。"
                )
                return
            await self._set_baseline(umo, *choice)
            self._pending.pop(umo, None)
            yield event.plain_result(
                f"基准已改为 {_label(*choice)}，之后这会话用它就不再拦。"
            )
            return

        yield event.plain_result(f"不认识这个参数：{tokens[0]}\n" + self._describe(umo))

    @filter.command("model")
    async def model_command(self, event: AstrMessageEvent):
        """查看 / 调整本会话的模型基准。"""
        event.stop_event()
        async for result in self._model_command(event, event.message_str or ""):
            yield result

    @filter.command("模型")
    async def model_command_cn(self, event: AstrMessageEvent):
        """查看 / 调整本会话的模型基准（中文别名）。"""
        event.stop_event()
        async for result in self._model_command(event, event.message_str or ""):
            yield result