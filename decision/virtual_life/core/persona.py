from __future__ import annotations

from dataclasses import dataclass

from astrbot.api import logger


@dataclass(slots=True, frozen=True)
class PersonaContext:
    id: str
    prompt: str


class PersonaResolver:
    def __init__(self, context):
        self.context = context

    async def resolve(self, umo: str | None) -> PersonaContext:
        if umo:
            resolver = getattr(self.context.persona_manager, "resolve_selected_persona", None)
            if callable(resolver):
                platform_name = ""
                try:
                    platform = self.context.get_platform_inst(umo.split(":", 1)[0])
                    platform_name = platform.meta().name if platform else ""
                except (AttributeError, ValueError):
                    pass
                try:
                    resolved = await resolver(umo=umo, platform_name=platform_name)
                    if isinstance(resolved, tuple) and len(resolved) >= 2:
                        pid, persona = resolved[0], resolved[1]
                        prompt = str((persona or {}).get("prompt", "") or "").strip()
                        if prompt:
                            return PersonaContext(str(pid or "default"), prompt)
                except TypeError:
                    pass
                except Exception as exc:
                    logger.warning("[虚拟人生] 读取会话人格失败 %s: %s", umo, exc)

        conversation_persona_id = None
        if umo:
            try:
                conv_mgr = getattr(self.context, "conversations", None) or getattr(
                    self.context, "conversation_manager", None
                )
                conversation_id = await conv_mgr.get_curr_conversation_id(umo)
                if conversation_id:
                    conversation = await conv_mgr.get_conversation(umo, conversation_id)
                    conversation_persona_id = getattr(conversation, "persona_id", None)
            except Exception as exc:
                logger.warning("[虚拟人生] 读取会话人格失败 %s: %s", umo, exc)

        if conversation_persona_id and conversation_persona_id != "[%None]":
            try:
                persona = await self.context.persona_manager.get_persona(conversation_persona_id)
                prompt = str(getattr(persona, "system_prompt", "") or "").strip()
                if prompt:
                    return PersonaContext(str(conversation_persona_id), prompt)
            except Exception:
                pass

        try:
            persona = await self.context.persona_manager.get_default_persona_v3(umo=umo)
            persona_id = str(persona.get("name", "default"))
            prompt = str(persona.get("prompt", "") or "You are a helpful and friendly assistant.")
            return PersonaContext(persona_id, prompt)
        except Exception as exc:
            logger.warning("[虚拟人生] 回退默认人格: %s", exc)
            return PersonaContext("default", "You are a helpful and friendly assistant.")

    async def resolve_id(self, persona_id: str, fallback_umo: str | None = None) -> PersonaContext:
        try:
            persona = await self.context.persona_manager.get_persona(persona_id)
            prompt = str(getattr(persona, "system_prompt", "") or "").strip()
            if prompt:
                return PersonaContext(persona_id, prompt)
        except Exception:
            pass
        try:
            persona = self.context.persona_manager.get_persona_v3_by_id(persona_id)
            if persona:
                return PersonaContext(persona_id, str(persona.get("prompt", "") or ""))
        except Exception:
            pass
        resolved = await self.resolve(fallback_umo)
        if resolved.id != persona_id:
            raise RuntimeError(f"无法加载已批准人格 {persona_id}")
        return resolved
