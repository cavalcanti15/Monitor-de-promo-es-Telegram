"""Monitor local de promoções do Telegram.

A sessão MTProto e a API hash ficam no armazenamento seguro nativo da plataforma.
As mensagens são filtradas no dispositivo e não são enviadas a um servidor próprio.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import unicodedata
import zlib
from pathlib import Path
from typing import Any

import flet as ft
import flet_notifications as ftn
import flet_secure_storage as fss
from telethon import TelegramClient, events, utils
from telethon.errors import SessionPasswordNeededError
from telethon.sessions import StringSession

APP_NAME = "Monitor de Promoções"
SECRET_API_HASH = "telegram.api_hash"
SECRET_SESSION = "telegram.session"
_RE_NUM_UNIDADE = re.compile(r"(\d)\s+(gb|tb|mb|kb)\b", re.IGNORECASE)


def _data_dir() -> Path:
    value = os.environ.get("FLET_APP_STORAGE_DATA")
    path = Path(value) if value else Path.home() / ".monitor-promocoes"
    path.mkdir(parents=True, exist_ok=True)
    return path


APP_CONFIG_PATH = _data_dir() / "config_monitor.json"


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        with path.open("r", encoding="utf-8") as handle:
            value = json.load(handle)
        return value if isinstance(value, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _atomic_write(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_suffix(path.suffix + ".tmp")
    with temp_path.open("w", encoding="utf-8") as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp_path, path)


def _config_candidates() -> list[Path]:
    candidates = [APP_CONFIG_PATH, Path.home() / "config_monitor.json"]
    unique: list[Path] = []
    for path in candidates:
        if path not in unique:
            unique.append(path)
    return unique


def load_config() -> tuple[dict[str, Any], dict[str, str]]:
    raw: dict[str, Any] = {}
    for path in _config_candidates():
        candidate = _read_json(path)
        if candidate is not None:
            raw = candidate
            break

    legacy_secrets = {
        SECRET_API_HASH: str(raw.get("api_hash") or ""),
        SECRET_SESSION: str(raw.get("session_string") or ""),
    }

    old_groups = raw.get("grupos")
    selected_groups = raw.get("groups", old_groups or [])
    if "monitor_all_groups" in raw:
        monitor_all = bool(raw["monitor_all_groups"])
    elif "groups" not in raw:
        # Preserve the old app's explicit behavior for existing configurations.
        monitor_all = not bool(old_groups)
    else:
        monitor_all = False

    old_notifications = raw.get("notifications", {})
    if not isinstance(old_notifications, dict):
        old_notifications = {}
    rules = raw.get("rules", raw.get("regras", []))
    if not isinstance(rules, list):
        rules = []
    rules = [rule for rule in rules if isinstance(rule, dict)]
    seen_keys = raw.get("seen_message_keys", [])
    if not isinstance(seen_keys, list):
        seen_keys = []
    cfg = {
        "api_id": int(raw.get("api_id") or 0),
        "phone": str(raw.get("phone") or raw.get("telefone") or "+55"),
        "groups": sorted({int(value) for value in selected_groups if str(value).lstrip("-").isdigit()}),
        "monitor_all_groups": monitor_all,
        "rules": rules if isinstance(rules, list) else [],
        "notifications": {
            "local": bool(old_notifications.get("local", old_notifications.get("popup", True))),
            "saved_messages": bool(old_notifications.get("saved_messages", True)),
        },
        "monitor_on_start": bool(raw.get("monitor_on_start", False)),
        "seen_message_keys": [str(value) for value in seen_keys][-2000:],
    }
    return cfg, legacy_secrets


def save_config(cfg: dict[str, Any]) -> None:
    safe_cfg = dict(cfg)
    safe_cfg.pop("api_hash", None)
    safe_cfg.pop("session_string", None)
    _atomic_write(APP_CONFIG_PATH, safe_cfg)


def scrub_legacy_secret_files() -> None:
    for path in _config_candidates():
        raw = _read_json(path)
        if raw is None or not ("api_hash" in raw or "session_string" in raw):
            continue
        raw.pop("api_hash", None)
        raw.pop("session_string", None)
        _atomic_write(path, raw)


def normalizar(texto: str) -> str:
    decomposed = unicodedata.normalize("NFKD", texto.casefold())
    plain = "".join(char for char in decomposed if not unicodedata.combining(char))
    return _RE_NUM_UNIDADE.sub(r"\1\2", plain)


def separar_termos(texto: str) -> list[str]:
    found: list[str] = []
    for part in re.split(r"[,;\n]+", texto):
        value = part.strip()
        if value and value.casefold() not in {item.casefold() for item in found}:
            found.append(value)
    return found


def parse_preco_brl(texto: str) -> float | None:
    value = (texto or "").strip()
    if not value:
        return None
    cleaned = re.sub(r"[^\d,\.]", "", value)
    if not cleaned:
        return None
    if "," in cleaned and "." in cleaned:
        # Formato pt-BR: 1.234,56
        cleaned = cleaned.replace(".", "").replace(",", ".")
    elif "," in cleaned:
        cleaned = cleaned.replace(",", ".")
    elif "." in cleaned:
        # Apenas pontos: pode ser milhar (1.234.567) ou decimal
        if re.fullmatch(r"\d{1,3}(?:\.\d{3})+", cleaned):
            cleaned = cleaned.replace(".", "")
    try:
        number = float(cleaned)
    except ValueError:
        return None
    return number if number >= 0 else None


_RE_PRICE_BRL = re.compile(
    r"R\$\s*([0-9]{1,3}(?:\.[0-9]{3})*(?:,[0-9]{2})?|[0-9]+(?:,[0-9]{2})?)",
    re.IGNORECASE,
)


def extrair_precos_brl(texto: str) -> list[float]:
    prices: list[float] = []
    source = texto or ""
    for match in _RE_PRICE_BRL.finditer(source):
        prefix = source[max(0, match.start() - 24):match.start()]
        # Ignora parcelas como "12x de R$ 50" / "10x R".
        if re.search(r"\d+\s*x\s*(?:de\s*)?$", prefix, re.IGNORECASE):
            continue
        value = parse_preco_brl(match.group(1))
        if value is not None:
            prices.append(value)
    return prices


def formatar_preco_brl(value: float) -> str:
    formatted = f"{value:,.2f}"
    return "R$ " + formatted.replace(",", "X").replace(".", ",").replace("X", ".")


def diagnosticar_regras(texto: str, rules: list[dict[str, Any]]) -> list[dict[str, Any]]:
    normalized_text = normalizar(texto)
    results: list[dict[str, Any]] = []
    prices: list[float] | None = None
    for rule in rules:
        name = str(rule.get("name") or "Alerta").strip() or "Alerta"

        required_terms = [str(term).strip() for term in rule.get("all", []) if str(term).strip()]
        missing = next((term for term in required_terms if normalizar(term) not in normalized_text), None)
        if missing is not None:
            results.append({"name": name, "matched": False, "reason": f"faltou a palavra: {missing}"})
            continue
        if not required_terms:
            results.append({"name": name, "matched": False, "reason": "a regra n?o tem palavras obrigat?rias"})
            continue

        excluded_terms = [str(term).strip() for term in rule.get("exclude", []) if str(term).strip()]
        found_excluded = next((term for term in excluded_terms if normalizar(term) in normalized_text), None)
        if found_excluded is not None:
            results.append({"name": name, "matched": False, "reason": f"cont?m palavra ignorada: {found_excluded}"})
            continue

        alternative_groups = rule.get("any_groups", [])
        if not alternative_groups and rule.get("any"):
            alternative_groups = [rule.get("any", [])]
        missing_group = False
        for group in alternative_groups:
            alternatives = [str(term).strip() for term in group if str(term).strip()]
            if alternatives and not any(normalizar(term) in normalized_text for term in alternatives):
                missing_group = True
                break
        if missing_group:
            results.append({"name": name, "matched": False, "reason": "nenhuma das alternativas apareceu"})
            continue

        max_price = rule.get("max_price")
        if max_price is not None:
            try:
                ceiling = float(max_price)
            except (TypeError, ValueError):
                ceiling = None
            if ceiling is not None:
                if prices is None:
                    prices = extrair_precos_brl(texto)
                if not prices:
                    results.append({
                        "name": name,
                        "matched": False,
                        "reason": f"nenhum pre?o encontrado no texto (teto: {formatar_preco_brl(ceiling)})",
                    })
                    continue
                within = [price for price in prices if price <= ceiling]
                if not within:
                    lowest = min(prices)
                    results.append({
                        "name": name,
                        "matched": False,
                        "reason": f"pre?o encontrado {formatar_preco_brl(lowest)} acima do teto de {formatar_preco_brl(ceiling)}",
                    })
                    continue

        results.append({"name": name, "matched": True, "reason": "combinaria e geraria notifica??o"})
    return results


def checar_regras(texto: str, rules: list[dict[str, Any]]) -> list[str]:
    return [item["name"] for item in diagnosticar_regras(texto, rules) if item["matched"]]


def _peer_id(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


async def main(page: ft.Page) -> None:
    page.title = APP_NAME
    page.theme_mode = ft.ThemeMode.SYSTEM
    page.theme = ft.Theme(color_scheme_seed=ft.Colors.INDIGO)
    page.padding = 18
    page.scroll = ft.ScrollMode.AUTO

    cfg, legacy_secrets = load_config()
    secure = fss.SecureStorage()
    notifications = ftn.Notifications(windows_app_name=APP_NAME)

    secret_api_hash = ""
    secret_session = ""
    secure_ready = True
    migration_message = ""
    try:
        secret_api_hash = (await secure.get(SECRET_API_HASH)) or ""
        secret_session = (await secure.get(SECRET_SESSION)) or ""
        for key, legacy_value in legacy_secrets.items():
            current = secret_api_hash if key == SECRET_API_HASH else secret_session
            if legacy_value and not current:
                await secure.set(key, legacy_value)
                current = (await secure.get(key)) or ""
                if current != legacy_value:
                    raise RuntimeError("A migração do armazenamento protegido não foi confirmada.")
                if key == SECRET_API_HASH:
                    secret_api_hash = current
                else:
                    secret_session = current
        if any(legacy_secrets.values()):
            scrub_legacy_secret_files()
            save_config(cfg)
            migration_message = "Credenciais antigas movidas para o armazenamento protegido."
    except Exception:
        secure_ready = False
        migration_message = (
            "Não foi possível abrir o armazenamento protegido. "
            "O arquivo anterior foi preservado; nenhuma credencial foi apagada."
        )

    api_id_field = ft.TextField(
        label="API ID",
        value=str(cfg["api_id"] or ""),
        width=180,
        keyboard_type=ft.KeyboardType.NUMBER,
    )
    api_hash_field = ft.TextField(
        label="API HASH",
        password=True,
        can_reveal_password=True,
        hint_text="Guardado no dispositivo após conectar",
    )
    phone_field = ft.TextField(
        label="Telefone com código do país",
        value=cfg["phone"],
        hint_text="+55...",
        width=280,
        keyboard_type=ft.KeyboardType.PHONE,
    )
    code_field = ft.TextField(
        label="Código enviado pelo Telegram",
        visible=False,
        width=280,
        keyboard_type=ft.KeyboardType.NUMBER,
    )
    password_field = ft.TextField(
        label="Senha de verificação em duas etapas",
        password=True,
        can_reveal_password=True,
        visible=False,
        width=320,
    )
    status_text = ft.Text(value="Desconectado", size=16, weight=ft.FontWeight.BOLD)
    status_detail = ft.Text(value="Conecte sua conta para carregar os grupos.", color=ft.Colors.GREY_700)
    alerts_text = ft.Text(value="Alertas nesta execução: 0", color=ft.Colors.GREY_700)

    all_groups_switch = ft.Switch(
        label="Monitorar todos os grupos e canais",
        value=cfg["monitor_all_groups"],
    )
    group_list = ft.Column(controls=[], spacing=4)
    rule_list = ft.Column(controls=[], spacing=8)

    rule_name_field = ft.TextField(label="Nome do alerta", hint_text="Ex.: SSD 2 TB")
    required_field = ft.TextField(
        label="Todas estas palavras",
        hint_text="ssd, 2tb",
    )
    alternatives_field = ft.TextField(
        label="Qualquer uma destas opções (opcional)",
        hint_text="1tb, 2tb, 4tb",
    )
    exclude_field = ft.TextField(
        label="Ignorar se tiver alguma destas palavras (opcional)",
        hint_text="usado, recondicionado",
    )
    max_price_field = ft.TextField(
        label="Preço máximo (opcional)",
        hint_text="Ex.: 600, 600,00 ou 1.234,56",
    )
    local_notifications_switch = ft.Switch(
        label="Notificação no Windows",
        value=cfg["notifications"]["local"],
    )
    saved_messages_switch = ft.Switch(
        label="Também guardar os alertas em Mensagens Salvas",
        value=cfg["notifications"]["saved_messages"],
    )

    connect_button = ft.Button(content="Conectar ao Telegram")
    confirm_button = ft.Button(content="Confirmar código", visible=False)
    load_groups_button = ft.Button(content="Atualizar grupos", disabled=True)
    start_button = ft.Button(content="Iniciar monitor", disabled=True)
    stop_button = ft.Button(content="Parar monitor", disabled=True)
    remove_session_button = ft.TextButton(content="Remover sessão guardada")
    phone_code_hash: str | None = None
    awaiting_password = False
    client: TelegramClient | None = None
    monitor_task: asyncio.Task[Any] | None = None
    monitoring = False
    registered_handlers: list[tuple[Any, Any]] = []
    alert_count = 0
    group_entities: dict[int, Any] = {}

    def update_status(message: str, active: bool = False, detail: str | None = None) -> None:
        status_text.value = message
        status_text.color = ft.Colors.GREEN_700 if active else ft.Colors.BLUE_GREY_700
        if detail is not None:
            status_detail.value = detail
        page.update()

    def persist_settings() -> None:
        cfg["notifications"] = {
            "local": bool(local_notifications_switch.value),
            "saved_messages": bool(saved_messages_switch.value),
        }
        cfg["monitor_all_groups"] = bool(all_groups_switch.value)
        save_config(cfg)

    def on_all_groups_change(e: ft.ControlEvent) -> None:
        cfg["monitor_all_groups"] = bool(e.control.value)
        save_config(cfg)

    def on_notification_change(e: ft.ControlEvent) -> None:
        persist_settings()

    all_groups_switch.on_change = on_all_groups_change
    local_notifications_switch.on_change = on_notification_change
    saved_messages_switch.on_change = on_notification_change

    def render_rules() -> None:
        rule_list.controls.clear()
        if not cfg["rules"]:
            rule_list.controls.append(
                ft.Text(value="Nenhum alerta criado.", italic=True, color=ft.Colors.GREY_700)
            )
        for index, rule in enumerate(cfg["rules"]):
            required = ", ".join(rule.get("all", []))
            alternatives = ", ".join(rule.get("any_groups", [[]])[0]) if rule.get("any_groups") else ""
            excluded = ", ".join(rule.get("exclude", []))
            detail = f"Precisa: {required}"
            if alternatives:
                detail += f" · Alternativas: {alternatives}"
            if excluded:
                detail += f" · Ignorar: {excluded}"
            max_price = rule.get("max_price")
            if isinstance(max_price, (int, float)):
                detail += f" · Até: {formatar_preco_brl(float(max_price))}"

            def remove_rule(e: ft.ControlEvent, position: int = index) -> None:
                cfg["rules"].pop(position)
                save_config(cfg)
                render_rules()

            rule_list.controls.append(
                ft.Container(
                    content=ft.Row(
                        controls=[
                            ft.Column(
                                controls=[
                                    ft.Text(value=rule.get("name", "Alerta"), weight=ft.FontWeight.BOLD),
                                    ft.Text(value=detail, size=12, color=ft.Colors.GREY_700),
                                ],
                                expand=True,
                                spacing=2,
                            ),
                            ft.IconButton(
                                icon=ft.Icons.DELETE_OUTLINE,
                                tooltip="Remover alerta",
                                on_click=remove_rule,
                            ),
                        ],
                        alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                    ),
                    padding=10,
                    border_radius=10,
                    bgcolor=ft.Colors.GREY_100,
                )
            )
        page.update()

    def add_rule(e: ft.ControlEvent) -> None:
        name = (rule_name_field.value or "").strip()
        required = separar_termos(required_field.value or "")
        alternatives = separar_termos(alternatives_field.value or "")
        excluded = separar_termos(exclude_field.value or "")
        max_price_text = (max_price_field.value or "").strip()
        max_price = parse_preco_brl(max_price_text) if max_price_text else None
        if max_price_text and max_price is None:
            update_status("Preço máximo inválido.", detail="Use formatos como 600, 600,00 ou 1.234,56.")
            return
        if not name or not required:
            update_status("Complete o nome e pelo menos uma palavra obrigatória.")
            return

        rule = {
            "name": name,
            "all": required,
            "any_groups": [alternatives] if alternatives else [],
            "exclude": excluded,
            "max_price": max_price,
        }
        cfg["rules"] = [
            current for current in cfg["rules"]
            if str(current.get("name", "")).casefold() != name.casefold()
        ]
        cfg["rules"].append(rule)
        save_config(cfg)
        rule_name_field.value = ""
        required_field.value = ""
        alternatives_field.value = ""
        exclude_field.value = ""
        max_price_field.value = ""
        render_rules()
        update_status(f'Alerta "{name}" salvo.')

    rule_button = ft.Button(content="Salvar alerta", on_click=add_rule)

    async def load_groups(e: ft.ControlEvent | None = None) -> None:
        if not client or not client.is_connected() or not await client.is_user_authorized():
            update_status("Conecte sua conta antes de carregar os grupos.")
            return
        load_groups_button.disabled = True
        status_detail.value = "Buscando grupos e canais da sua conta…"
        page.update()
        group_entities.clear()
        controls: list[ft.Control] = []
        try:
            async for dialog in client.iter_dialogs():
                if not (dialog.is_group or dialog.is_channel):
                    continue
                peer_id = utils.get_peer_id(dialog.entity)
                group_entities[peer_id] = dialog.entity

                def toggle_group(event: ft.ControlEvent, selected_id: int = peer_id) -> None:
                    ids = {_peer_id(value) for value in cfg["groups"]}
                    ids.discard(None)
                    if event.control.value:
                        ids.add(selected_id)
                    else:
                        ids.discard(selected_id)
                    cfg["groups"] = sorted(ids)
                    save_config(cfg)

                controls.append(
                    ft.Checkbox(
                        label=dialog.name,
                        value=peer_id in cfg["groups"],
                        on_change=toggle_group,
                    )
                )
            group_list.controls = controls or [
                ft.Text(value="Nenhum grupo ou canal apareceu nesta conta.", color=ft.Colors.GREY_700)
            ]
            status_detail.value = f"{len(group_entities)} grupos e canais disponíveis. Marque os que quer acompanhar."
        except Exception:
            status_detail.value = "Não foi possível carregar os grupos. Verifique a conexão com o Telegram."
        finally:
            load_groups_button.disabled = False
            page.update()

    load_groups_button.on_click = load_groups

    def _message_key(event: Any) -> str:
        text = (getattr(event, "raw_text", None) or "").strip()
        text_hash = hashlib.sha1(normalizar(text).encode("utf-8")).hexdigest()[:12]
        return f"{event.chat_id}:{event.id}:{text_hash}"

    async def _notify_match(event: Any, matched_rules: list[str], group_name: str, text: str) -> None:
        nonlocal alert_count
        if not local_notifications_switch.value and not saved_messages_switch.value:
            return
        key = _message_key(event)
        seen_values = [str(value) for value in cfg.get("seen_message_keys", [])]
        if key in set(seen_values):
            return

        link = ""
        chat = await event.get_chat()
        username = getattr(chat, "username", None)
        if username:
            link = f"https://t.me/{username}/{event.id}"

        snippet = re.sub(r"\s+", " ", text).strip()[:220]
        title = "Oferta encontrada"
        body = f"{group_name} · {', '.join(matched_rules)}: {snippet}"
        if local_notifications_switch.value:
            notification_id = zlib.crc32(key.encode("utf-8")) & 0x7FFFFFFF
            try:
                await notifications.show(
                    id=notification_id or 1,
                    title=title,
                    body=body,
                    payload=link or None,
                )
            except Exception:
                pass

        if saved_messages_switch.value:
            lines = [
                "Oferta encontrada",
                f"Alerta: {', '.join(matched_rules)}",
                f"Grupo: {group_name}",
                "",
                text[:1200],
            ]
            if link:
                lines.extend(["", link])
            await client.send_message("me", "\n".join(lines), parse_mode=None)

        seen_values.append(key)
        cfg["seen_message_keys"] = seen_values[-2000:]
        save_config(cfg)
        alert_count += 1
        alerts_text.value = f"Alertas nesta execução: {alert_count}"
        page.update()

    async def handle_new_message(event: Any) -> None:
        if event.out or event.is_private or not (event.is_group or event.is_channel):
            return
        peer_id = _peer_id(event.chat_id)
        if peer_id is None:
            return
        if not cfg["monitor_all_groups"] and peer_id not in {_peer_id(value) for value in cfg["groups"]}:
            return

        text = (event.raw_text or "").strip()
        if not text:
            return
        matched = checar_regras(text, cfg["rules"])
        if not matched:
            return

        try:
            chat = await event.get_chat()
            group_name = getattr(chat, "title", None) or getattr(chat, "username", None) or "Grupo do Telegram"
            await _notify_match(event, matched, group_name, text)
        except Exception:
            # One bad update must not stop the Telegram listener.
            return

    async def watch_connection() -> None:
        nonlocal monitoring
        try:
            if client:
                await client.run_until_disconnected()
        except asyncio.CancelledError:
            raise
        except Exception:
            monitoring = False
            start_button.disabled = False
            stop_button.disabled = True
            update_status("A conexão com o Telegram caiu.", detail="Reconecte para continuar recebendo alertas.")
        else:
            if monitoring:
                monitoring = False
                start_button.disabled = False
                stop_button.disabled = True
                update_status("Monitor parado.", detail="A conexão com o Telegram foi encerrada.")

    async def on_connect(e: ft.ControlEvent | None = None) -> None:
        nonlocal client, phone_code_hash, awaiting_password, secret_api_hash, secret_session
        if not secure_ready:
            update_status("Armazenamento protegido indisponível.", detail=migration_message)
            return

        try:
            api_id_text = (api_id_field.value or "").strip()
            if not api_id_text.isdigit() or int(api_id_text) <= 0:
                update_status("Informe um API ID válido.")
                return
            api_hash = (api_hash_field.value or "").strip() or secret_api_hash
            phone = (phone_field.value or "").strip()
            if not api_hash or len(phone) < 6:
                update_status("Informe API HASH e telefone com código do país.")
                return

            if api_hash_field.value:
                await secure.set(SECRET_API_HASH, api_hash)
                secret_api_hash = api_hash

            cfg["api_id"] = int(api_id_text)
            cfg["phone"] = phone
            save_config(cfg)

            if client and client.is_connected():
                await client.disconnect()
            session_string = (await secure.get(SECRET_SESSION)) or secret_session or ""
            client = TelegramClient(
                StringSession(session_string),
                cfg["api_id"],
                api_hash,
            )
            await client.connect()

            if await client.is_user_authorized():
                secret_session = client.session.save()
                await secure.set(SECRET_SESSION, secret_session)
                awaiting_password = False
                code_field.visible = False
                confirm_button.visible = False
                password_field.visible = False
                load_groups_button.disabled = False
                start_button.disabled = False
                update_status("Conta conectada.", active=True, detail="Agora selecione os grupos e inicie o monitor.")
                await load_groups()
                return

            sent = await client.send_code_request(phone)
            phone_code_hash = sent.phone_code_hash
            awaiting_password = False
            code_field.visible = True
            confirm_button.visible = True
            password_field.visible = False
            update_status("Digite no app o código que o Telegram enviou.")
        except Exception:
            update_status("Não foi possível conectar.", detail="Confira o API ID, API HASH, telefone e conexão com a internet.")
        finally:
            page.update()

    connect_button.on_click = on_connect

    async def on_confirm_code(e: ft.ControlEvent | None = None) -> None:
        nonlocal secret_session, awaiting_password
        if not client or not phone_code_hash:
            update_status("Peça um novo código antes de confirmar.")
            return

        try:
            if awaiting_password:
                two_factor = (password_field.value or "").strip()
                if not two_factor:
                    password_field.visible = True
                    update_status("Sua conta usa verificação em duas etapas; informe a senha somente neste app.")
                    return
                await client.sign_in(password=two_factor)
            else:
                code = (code_field.value or "").strip()
                if not code:
                    update_status("Digite o código recebido no Telegram.")
                    return
                try:
                    await client.sign_in(
                        phone=phone_field.value.strip(),
                        code=code,
                        phone_code_hash=phone_code_hash,
                    )
                except SessionPasswordNeededError:
                    awaiting_password = True
                    password_field.visible = True
                    update_status("Sua conta usa verificação em duas etapas; informe a senha somente neste app.")
                    return

            secret_session = client.session.save()
            await secure.set(SECRET_SESSION, secret_session)
            awaiting_password = False
            code_field.visible = False
            confirm_button.visible = False
            password_field.visible = False
            load_groups_button.disabled = False
            start_button.disabled = False
            update_status("Conta conectada.", active=True, detail="Agora selecione os grupos e inicie o monitor.")
            await load_groups()
        except Exception:
            update_status("Não foi possível confirmar o código.", detail="Peça outro código no app se ele expirou; não envie códigos neste chat.")
        finally:
            page.update()

    confirm_button.on_click = on_confirm_code

    async def on_start_monitor(e: ft.ControlEvent | None = None) -> None:
        nonlocal monitoring, registered_handlers, monitor_task
        if not client or not client.is_connected() or not await client.is_user_authorized():
            # Ao reiniciar após parar, reconecta automaticamente usando a sessão salva.
            if secret_session or secret_api_hash:
                await on_connect()
            if not client or not client.is_connected() or not await client.is_user_authorized():
                update_status(
                    "Não foi possível iniciar o monitor.",
                    detail="A reconexão automática falhou. Verifique a conexão e conecte sua conta novamente.",
                )
                return
        selected = {_peer_id(value) for value in cfg["groups"]}
        selected.discard(None)
        if not cfg["monitor_all_groups"] and not selected:
            update_status("Selecione pelo menos um grupo ou ative o monitoramento de todos.")
            return
        if not cfg["rules"]:
            update_status("Crie pelo menos um alerta antes de iniciar.")
            return
        if not local_notifications_switch.value and not saved_messages_switch.value:
            update_status("Ative pelo menos uma forma de receber os alertas.")
            return
        if monitoring:
            return

        try:
            await notifications.request_permissions()
        except Exception:
            pass
        registered_handlers.clear()
        for event_builder in (events.NewMessage(incoming=True), events.MessageEdited(incoming=True)):
            client.add_event_handler(handle_new_message, event_builder)
            registered_handlers.append((handle_new_message, event_builder))
        monitoring = True
        cfg["monitor_on_start"] = True
        save_config(cfg)
        start_button.disabled = True
        stop_button.disabled = False
        update_status("Monitorando grupos do Telegram.", active=True, detail="O app precisa permanecer aberto no Windows para manter a conexão.")
        monitor_task = asyncio.create_task(watch_connection())

    start_button.on_click = on_start_monitor

    async def on_stop_monitor(e: ft.ControlEvent | None = None, clear_session: bool = False) -> None:
        nonlocal monitoring, registered_handlers, client, monitor_task, secret_session, secret_api_hash, phone_code_hash, awaiting_password
        monitoring = False
        cfg["monitor_on_start"] = False
        save_config(cfg)
        if client and registered_handlers:
            for handler, event_builder in registered_handlers:
                try:
                    client.remove_event_handler(handler, event_builder)
                except Exception:
                    pass
            registered_handlers.clear()
        if client and client.is_connected():
            await client.disconnect()
        if monitor_task and not monitor_task.done():
            monitor_task.cancel()
        monitor_task = None
        if clear_session:
            awaiting_password = False
            phone_code_hash = None
            await secure.remove(SECRET_SESSION)
            await secure.remove(SECRET_API_HASH)
            secret_session = ""
            secret_api_hash = ""
            api_hash_field.value = ""
            code_field.value = ""
            password_field.value = ""
            connect_button.disabled = False
            load_groups_button.disabled = True
            start_button.disabled = True
            status_detail.value = "A sessão protegida foi removida deste dispositivo."
            status_text.value = "Desconectado"
            status_text.color = ft.Colors.BLUE_GREY_700
        stop_button.disabled = True
        start_button.disabled = not bool(secret_session)
        if not clear_session:
            update_status("Monitor parado.", detail="Sua sessão continua guardada com proteção do sistema.")
        page.update()

    stop_button.on_click = on_stop_monitor
    remove_session_button.on_click = lambda e: asyncio.create_task(on_stop_monitor(e, clear_session=True))

    def create_section(title: str, subtitle: str, controls: list[ft.Control]) -> ft.Control:
        return ft.Card(
            content=ft.Container(
                content=ft.Column(
                    controls=[
                        ft.Text(value=title, size=19, weight=ft.FontWeight.BOLD),
                        ft.Text(value=subtitle, size=13, color=ft.Colors.GREY_700),
                        *controls,
                    ],
                    spacing=12,
                ),
                padding=18,
            )
        )

    connection_section = create_section(
        "1. Conectar sua conta",
        "A conexão usa sua própria sessão do Telegram. Digite as credenciais somente neste app.",
        [
            ft.Column(controls=[api_id_field, api_hash_field, phone_field], spacing=10),
            ft.Column(
                controls=[connect_button, code_field, password_field, confirm_button],
                spacing=10,
                horizontal_alignment=ft.CrossAxisAlignment.START,
            ),
            ft.Text(
                value="O API HASH e a sessão ficam no armazenamento seguro do Windows. O app não envia as mensagens a um servidor próprio.",
                size=12,
                color=ft.Colors.GREY_700,
            ),
            remove_session_button,
        ],
    )
    groups_section = create_section(
        "2. Escolher grupos",
        "O padrão para uma instalação nova é acompanhar somente os grupos marcados.",
        [
            ft.Row(controls=[load_groups_button, all_groups_switch], wrap=True),
            group_list,
        ],
    )
    rules_section = create_section(
        "3. Criar alertas",
        "Use termos obrigatórios, alternativas e palavras para ignorar.",
        [
            ft.Column(
                controls=[rule_name_field, required_field, alternatives_field, exclude_field, max_price_field],
                spacing=10,
            ),
            rule_button,
            rule_list,
        ],
    )
    preferences_section = create_section(
        "4. Notificações",
        "Escolha como receber cada correspondência encontrada.",
        [
            ft.Row(controls=[local_notifications_switch, saved_messages_switch], wrap=True),
            ft.Row(controls=[start_button, stop_button], wrap=True),
            alerts_text,
        ],
    )

    test_input_field = ft.TextField(
        label="Cole aqui um exemplo de mensagem de promoção",
        multiline=True,
        min_lines=4,
        max_lines=8,
    )
    test_results = ft.Column(controls=[], spacing=6)

    def on_test_alert(e: ft.ControlEvent) -> None:
        text = (test_input_field.value or "").strip()
        test_results.controls.clear()
        if not text:
            test_results.controls.append(
                ft.Text(value="Cole uma mensagem de exemplo para testar.", color=ft.Colors.GREY_700)
            )
            page.update()
            return
        if not cfg["rules"]:
            test_results.controls.append(
                ft.Text(value="Nenhum alerta criado para testar.", color=ft.Colors.GREY_700)
            )
            page.update()
            return
        for item in diagnosticar_regras(text, cfg["rules"]):
            if item["matched"]:
                test_results.controls.append(
                    ft.Text(
                        value=f"✅ {item['name']} — combinaria e geraria notificação",
                        color=ft.Colors.GREEN_700,
                    )
                )
            else:
                test_results.controls.append(
                    ft.Text(
                        value=f"❌ {item['name']} — não combinaria: {item['reason']}.",
                        color=ft.Colors.RED_700,
                    )
                )
        page.update()

    test_button = ft.Button(content="Testar", on_click=on_test_alert)

    test_section = create_section(
        "5. Testar alerta",
        "Teste localmente suas regras com uma mensagem de exemplo. Nada é enviado ao Telegram e nenhuma notificação é gerada.",
        [
            test_input_field,
            ft.Row(controls=[test_button], wrap=True),
            test_results,
        ],
    )

    page.add(
        ft.Column(
            controls=[
                ft.Row(
                    controls=[
                        ft.Column(
                            controls=[
                                ft.Text(value="Promoções no Telegram", size=28, weight=ft.FontWeight.BOLD),
                                ft.Text(value="Acompanhe mensagens novas e receba alertas sem varrer os grupos.", color=ft.Colors.GREY_700),
                            ],
                            expand=True,
                            spacing=4,
                        ),
                        ft.Icon(icon=ft.Icons.NOTIFICATIONS_ACTIVE, size=34, color=ft.Colors.INDIGO_600),
                    ],
                    alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                ),
                ft.Container(
                    content=ft.Column(controls=[status_text, status_detail], spacing=4),
                    padding=14,
                    border_radius=12,
                    bgcolor=ft.Colors.INDIGO_50,
                ),
                connection_section,
                groups_section,
                rules_section,
                preferences_section,
                test_section,
                ft.Text(value=migration_message, size=12, color=ft.Colors.GREY_700),
            ],
            spacing=14,
            scroll=ft.ScrollMode.AUTO,
            expand=True,
        )
    )
    render_rules()

    if cfg["monitor_on_start"] and secret_session and cfg["api_id"]:
        await on_connect()
        if client and client.is_connected() and await client.is_user_authorized():
            await on_start_monitor()


ft.run(main)
