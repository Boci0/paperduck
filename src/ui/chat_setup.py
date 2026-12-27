"""AI chat Setup page and header model switcher (mixed into AiChat)."""

from __future__ import annotations

from PyQt6.QtCore import QPoint, Qt, QUrl
from PyQt6.QtGui import QActionGroup, QDesktopServices
from PyQt6.QtWidgets import QFormLayout, QHBoxLayout, QLabel, QLineEdit, QMenu, QPushButton, QWidget

from src.tools.ai_assist import (
    BRAVE_KEY_PAGE,
    BRAVE_URL,
    GEMINI_TIERS,
    KEY_PAGES,
    PRESETS,
    THINKING_LEVELS,
    AiJob,
    ModelInfo,
    cached_gemini_helpers,
    deepseek_balance,
    delete_key,
    fit_thinking,
    is_anthropic,
    is_deepseek,
    is_gemini,
    list_models,
    load_key,
    save_key,
    thinking_levels,
    valid_key,
    valid_model,
    validate_base_url,
)
from src.tools.decision_model import DECISION_MODES, DEFAULT_DECISION_MODEL, cached_decision_models, resolve_decision_model
from src.graphics.palette import ON_YOLK, YOLK
from src.ui.chat_widgets import _BUTTON_CSS, _FIELD_CSS, balance_note, friendly_error, model_label
from src.ui.context_menu import style_menu
from src.ui.theme import ACCENT_HEX, DANGER_HEX, TEXT_DIM_HEX, TEXT_HEX, PaperCombo, ui_font


class ChatSetupMixin:
    """Methods of AiChat; widgets and state live on AiChat itself."""

    # ------------------------------------------------------------------ setup page

    def _build_setup(self) -> QWidget:
        page = QWidget()
        form = QFormLayout(page)
        form.setContentsMargins(8, 6, 8, 6)
        form.setHorizontalSpacing(12)
        form.setVerticalSpacing(9)
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        heading = QLabel("Model settings")
        heading.setFont(ui_font(12, bold=True))
        heading.setStyleSheet(f"color: {TEXT_HEX}; padding-bottom: 3px;")
        form.addRow(heading)
        self._provider = PaperCombo()
        for key, (label, _url, _model) in PRESETS.items():
            self._provider.addItem(label, key)
        self._provider.addItem("Custom (OpenAI-compatible)", "custom")
        self._provider.currentIndexChanged.connect(self._on_provider_picked)
        self._url = QLineEdit()
        self._url.setPlaceholderText("https://... or http://localhost:port/v1")
        self._model = QLineEdit()
        self._model.setPlaceholderText("model name, e.g. deepseek-flash")
        self._key = QLineEdit()
        self._key.setMinimumWidth(100)
        self._key.setEchoMode(QLineEdit.EchoMode.Password)
        self._key.setToolTip("Stored in Windows Credential Manager, never in state.json")
        self._get_key = QPushButton("Get a key")
        self._get_key.clicked.connect(self._open_key_page)
        self._remove_key = QPushButton("Remove")
        self._remove_key.clicked.connect(lambda: self._forget_key(False))
        key_row = QHBoxLayout()
        key_row.setSpacing(6)
        key_row.addWidget(self._key, 1)
        key_row.addWidget(self._get_key)
        key_row.addWidget(self._remove_key)
        self._search_key = QLineEdit()
        self._search_key.setMinimumWidth(100)
        self._search_key.setEchoMode(QLineEdit.EchoMode.Password)
        self._search_key.setToolTip("Optional Brave Search API key (free tier). A saved DeepSeek key searches through DeepSeek first; with neither, web search uses DuckDuckGo, which often blocks it.")
        get_search = QPushButton("Get a key")
        get_search.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(BRAVE_KEY_PAGE)))
        self._remove_search = QPushButton("Remove")
        self._remove_search.clicked.connect(lambda: self._forget_key(True))
        search_row = QHBoxLayout()
        search_row.setSpacing(6)
        search_row.addWidget(self._search_key, 1)
        search_row.addWidget(get_search)
        search_row.addWidget(self._remove_search)
        self._thinking = PaperCombo()
        self._fill_thinking(self._plugin.base_url, self._plugin.thinking, self._plugin.model)
        for edit in (self._url, self._model):  # the level list follows the model and URL being typed
            edit.textEdited.connect(lambda _t="": self._fill_thinking(
                self._url.text(), self._thinking.currentData() or "off", self._model.text()))
        self._thinking.setToolTip("Think before answering: slower and more tokens, better at math and science")
        self._status = QLabel()
        self._status.setWordWrap(True)
        self._status.setTextFormat(Qt.TextFormat.PlainText)
        self._save_btn = QPushButton("Save and test")
        self._save_btn.clicked.connect(self._save_and_test)
        for widget in (self._provider, self._url, self._model, self._key, self._search_key, self._thinking):
            widget.setFont(ui_font(9.5))
            widget.setStyleSheet(f"QLineEdit, QComboBox {{ {_FIELD_CSS} }}"
                                 "QComboBox::drop-down { width: 22px; border: none; }"
                                 "QComboBox::down-arrow { image: none; }"
                                 f"QLineEdit:focus, QComboBox:focus {{ border-color: {ACCENT_HEX}; }}"
                                 f"QLineEdit:disabled {{ color: {TEXT_DIM_HEX}; }}")
        for widget in (self._get_key, get_search, self._remove_key, self._remove_search, self._save_btn):
            widget.setFont(ui_font(9))
            widget.setStyleSheet(_BUTTON_CSS.replace("6px 10px", "6px 8px") +
                                 f"QPushButton:focus {{ border-color: {ACCENT_HEX}; }}")
            widget.setCursor(Qt.CursorShape.PointingHandCursor)
        self._save_btn.setFont(ui_font(10, bold=True))
        self._save_btn.setStyleSheet(
            f"QPushButton {{ background: {YOLK}; color: {ON_YOLK}; padding: 7px; border-radius: 8px;"
            " border: 2px solid transparent; } QPushButton:hover { background: #FFDA80; }"
            f"QPushButton:focus {{ border-color: {TEXT_HEX}; }} QPushButton:pressed {{ background: #EDB33C; }}")
        for row_label, control, field in (("Provider", self._provider, self._provider),
                                          ("Base URL", self._url, self._url), ("Model", self._model, self._model),
                                          ("Thinking", self._thinking, self._thinking),
                                          ("API key", self._key, key_row), ("Search key", self._search_key, search_row)):
            label = self._form_label(row_label)
            label.setBuddy(control)
            control.setAccessibleName(row_label)
            form.addRow(label, field)
        for button, item in ((self._get_key, "API"), (get_search, "search"),
                             (self._remove_key, "API"), (self._remove_search, "search")):
            button.setAccessibleName(("Get " if button in (get_search, self._get_key) else "Remove ") + item + " key")
        self._status.setFont(ui_font(9))
        form.addRow(self._status)
        actions = QHBoxLayout()
        actions.setSpacing(8)
        back = QPushButton("Back to chat")
        back.setFont(ui_font(9))
        back.setStyleSheet(_BUTTON_CSS + f"QPushButton:focus {{ border-color: {ACCENT_HEX}; }}"
                           "QPushButton { padding: 9px 14px; }")
        back.setCursor(Qt.CursorShape.PointingHandCursor)
        back.clicked.connect(self.toggle_setup)
        actions.addWidget(back)
        actions.addWidget(self._save_btn, 1)
        form.addRow(actions)
        order = (self._provider, self._url, self._model, self._thinking, self._key, self._get_key,
                 self._remove_key, self._search_key, get_search, self._remove_search, back, self._save_btn)
        for first, second in zip(order, order[1:]):
            QWidget.setTabOrder(first, second)
        return page

    @staticmethod
    def _form_label(text: str) -> QLabel:
        label = QLabel(text)
        label.setFont(ui_font(9.5))
        label.setStyleSheet(f"color: {TEXT_DIM_HEX};")
        return label

    def _refresh_keys(self) -> None:
        """Short placeholders (they must fit beside two buttons) and Remove only when a key is saved."""
        try:
            has_key = bool(load_key(validate_base_url(self._url.text())))
        except ValueError:
            has_key = False
        has_search = bool(load_key(BRAVE_URL))
        self._key.setPlaceholderText("Saved" if has_key else "Paste API key")
        self._search_key.setPlaceholderText("Saved" if has_search else "Optional")
        self._remove_key.setEnabled(has_key)
        self._remove_search.setEnabled(has_search)
        self._remove_key.setVisible(has_key)
        self._remove_search.setVisible(has_search)

    def _forget_key(self, search: bool) -> None:
        try:
            url = BRAVE_URL if search else validate_base_url(self._url.text())
        except ValueError:
            return
        delete_key(url)
        self._refresh_keys()
        self._refresh_title()
        if getattr(self, "_voice_bar", None) is not None:
            self._voice_bar.refresh_status()
        self._set_status("Search key removed." if search else "API key removed.")

    def _fill_thinking(self, url: str, level: str, model: str = "") -> None:
        """Setup's Thinking choices: only the levels this provider has, `level` (or its nearest) selected."""
        self._thinking.clear()
        for each in thinking_levels(url, model):
            self._thinking.addItem(each.title(), each)
        self._thinking.setCurrentIndex(max(0, self._thinking.findData(fit_thinking(url, level, model))))

    def _load_setup(self) -> None:
        p = self._plugin
        self._provider.blockSignals(True)
        self._provider.setCurrentIndex(max(0, self._provider.findData(p.provider)))
        self._provider.blockSignals(False)
        self._url.setText(p.base_url)
        self._url.setEnabled(p.provider == "custom")
        self._model.setText(p.model)
        self._key.clear()
        self._search_key.clear()
        self._refresh_keys()
        self._get_key.setEnabled(p.provider in KEY_PAGES)
        self._fill_thinking(p.base_url, p.thinking, p.model)

    def _on_provider_picked(self) -> None:
        key = self._provider.currentData()
        if key in PRESETS:
            _label, url, model = PRESETS[key]
            self._url.setText(url)
            self._model.setText(model)
        self._url.setEnabled(key == "custom")
        self._get_key.setEnabled(key in KEY_PAGES)
        self._fill_thinking(self._url.text(), self._thinking.currentData() or "off", self._model.text())
        self._refresh_keys()

    def _open_key_page(self) -> None:
        page = KEY_PAGES.get(self._provider.currentData())
        if page:
            QDesktopServices.openUrl(QUrl(page))

    def _set_status(self, text: str, ok: bool | None = None) -> None:
        color = TEXT_DIM_HEX if ok is None else (ACCENT_HEX if ok else DANGER_HEX)
        self._status.setStyleSheet(f"color: {color};")
        self._status.setText(text)
        self._status.setVisible(bool(text))
        self._relayout()

    def _save_and_test(self) -> None:
        if self._job is not None:
            return
        provider = self._provider.currentData()
        try:
            url = validate_base_url(self._url.text())
        except ValueError:
            self._set_status("Use an https:// URL (plain http only for localhost).", False)
            return
        model = self._model.text().strip()
        if not valid_model(model):
            self._set_status("Enter a model name (letters, digits, - _ . : / only).", False)
            return
        search_key = self._search_key.text().strip()
        if search_key:
            if not valid_key(search_key) or not save_key(BRAVE_URL, search_key):
                self._set_status("That search key could not be saved.", False)
                return
            self._search_key.clear()
        key = self._key.text().strip()
        if key:
            if not valid_key(key):
                self._set_status("That key does not look right (no spaces, 8 to 512 characters).", False)
                return
            if not save_key(url, key):
                self._set_status("Could not save the key to Windows Credential Manager.", False)
                return
            self._key.clear()
        elif not load_key(url):
            self._set_status("Paste your API key first.", False)
            return
        p = self._plugin
        if provider in PRESETS:
            p.set_provider(provider)
        else:
            p.set_custom_url(url)
        p.model, p.thinking = model, self._thinking.currentData()
        self._refresh_keys()
        self._refresh_title()
        if getattr(self, "_voice_bar", None) is not None:
            self._voice_bar.refresh_status()
        self._set_status("Saved. Testing with a tiny request...")
        self._testing = True
        self._start_job([{"role": "user", "content": "Reply with the single word OK."}])

    # ------------------------------------------------------------------ attachments
    # ------------------------------------------------------------------ model switcher

    def _open_model_menu(self) -> None:
        """Header click: ACP session options when in ACP mode, or the provider's /models list in API mode."""
        if getattr(self, "_acp_active", lambda: False)():
            self._show_model_menu([], "")
            return
        p = self._plugin
        if p.base_url in self._models or not p.has_key():
            self._show_model_menu(self._models.get(p.base_url, []), "" if p.has_key() else "no key")
            return
        self._fetch_models(show=True)

    def _fetch_models(self, show: bool) -> None:
        """GET /models in the background (free, no tokens); `show` opens the menu when it lands. Without the
        menu it only fills in display names, since replies name just the alias (deepseek-flash, not its version)."""
        p = self._plugin
        if self._models_job is not None or not p.has_key():
            return
        url, key = p.base_url, load_key(p.base_url)
        job = self._models_job = AiJob(self)
        job.finished.connect(lambda models, error, u=url: self._on_models(u, models, error, show))
        job.start(lambda: list_models(url, key))
        if show:
            self._title.setText("Loading models...")
        if self._balance is None:
            self._last_info = None  # an opening fetch is a baseline, not a reply's charge
            self._fetch_balance()

    def _fetch_balance(self) -> None:
        """DeepSeek only: GET /user/balance (free) in the background. The drop since the last fetch is added to
        the newest reply's details line (approximate: a Watch pre-fetch in between counts too)."""
        p = self._plugin
        if (getattr(self, "_acp_active", lambda: False)()
                or self._balance_job is not None or not is_deepseek(p.base_url) or not p.has_key()):
            return
        key, info = load_key(p.base_url), self._last_info
        job = self._balance_job = AiJob(self)
        job.finished.connect(lambda got, error: self._on_balance(got, error, info))
        job.start(lambda: deepseek_balance(key))

    def _on_balance(self, got: tuple[str, float] | None, error: str, info: QLabel | None) -> None:
        if self._balance_job is not None:
            self._balance_job.deleteLater()
        self._balance_job = None
        if error or got is None:
            return
        self._balance = got
        if self._balance_start is None or self._balance_start[0] != got[0]:
            self._balance_start = got
        if info is not None and info is self._last_info:
            try:
                info.setText(f"{info.text()}  -  {balance_note(self._balance_start, got)}")
            except RuntimeError:  # the row was cleared (New chat) while the fetch ran
                pass
        self._refresh_title()

    def _model_name(self, model_id: str) -> str:
        """The provider's display name for a model id ("" until the list has loaded or when it gives none)."""
        return next((m.name for m in self._models.get(self._plugin.base_url, []) if m.id == model_id), "")

    def _on_models(self, url: str, models: list[ModelInfo] | None, error: str, show: bool = True) -> None:
        if self._models_job is not None:
            self._models_job.deleteLater()
        self._models_job = None
        if models:
            self._models[url] = models
        self._refresh_title()
        self.remote_changed.emit()
        if show and url == self._plugin.base_url and self.isVisible():
            self._show_model_menu(models or [], error or ("" if models else "empty list"))

    def _show_model_menu(self, models: list[ModelInfo], error: str = "") -> None:
        """Open the model switcher. A second click while it is already open must not stack a second menu:
        two overlapping menus draw two check marks and look like two models are selected."""
        if getattr(self, "_model_menu_open", False):
            return
        self._model_menu_open = True
        menu: QMenu | None = None
        try:
            menu = self._build_model_menu(models, error)
            menu.exec(self._title.mapToGlobal(QPoint(0, self._title.height() + 2)))
        finally:
            if menu is not None:
                menu.deleteLater()
            self._model_menu_open = False

    @staticmethod
    def _menu_model_label(model: ModelInfo) -> str:
        """Compact model display name for menus; drops redundant '(slug)' when name already spells the id."""
        name = (model.name or "").strip()
        mid = (model.id or "").strip()
        if not name:
            return mid.replace("&", "&&")
        norm_name = "".join(ch for ch in name.lower() if ch.isalnum())
        norm_id = "".join(ch for ch in mid.lower() if ch.isalnum())
        label = name if (norm_name == norm_id or (norm_id and norm_id in norm_name)) else f"{name}  ({mid})"
        return label.replace("&", "&&")

    def _build_model_menu(self, models: list[ModelInfo], error: str = "") -> QMenu:
        p = self._plugin
        menu = style_menu(QMenu(self))
        if getattr(self, "_acp_active", lambda: False)():
            return self._build_acp_model_menu(menu)
        if not getattr(self, "_remote_only", False) and hasattr(self, "_set_backend"):
            engine_menu = style_menu(QMenu("Engine: Paperduck API", menu))
            menu.addMenu(engine_menu)
            eg = QActionGroup(engine_menu)
            eg.setExclusive(True)
            for key, label in (("api", "Paperduck API (BYOK)"), ("acp", "Antigravity (ACP, local only)")):
                act = engine_menu.addAction(label)
                act.setCheckable(True)
                act.setChecked(key == "api")
                act.triggered.connect(lambda _c=False, k=key: self._set_backend(k))
                eg.addAction(act)
            menu.addSeparator()

        # 1. Models (primary choice, directly at top)
        model_group = QActionGroup(menu)  # one check mark, whatever the provider's list holds
        model_group.setExclusive(True)
        if p.model and all(m.id != p.model for m in models):
            models = [ModelInfo(p.model), *models]
        for model in models:
            action = menu.addAction(self._menu_model_label(model))
            action.setCheckable(True)
            action.setChecked(model.id == p.model)
            action.triggered.connect(lambda _c=False, m=model.id: self._pick(model=m))
            model_group.addAction(action)
        if error:
            menu.addAction(f"Could not list models ({friendly_error(error)})".replace("&", "&&")).setEnabled(False)

        menu.addSeparator()

        # 2. Thinking submenu (shows active level inline instead of 4 unlabeled top-level rows)
        cur_thinking = fit_thinking(p.base_url, p.thinking, p.model)
        think_menu = style_menu(QMenu(f"Thinking: {cur_thinking.title()}", menu))
        menu.addMenu(think_menu)
        think_group = QActionGroup(think_menu)
        think_group.setExclusive(True)
        for level in thinking_levels(p.base_url, p.model):
            action = think_menu.addAction(level.title())
            action.setCheckable(True)
            action.setChecked(level == cur_thinking)
            action.triggered.connect(lambda _c=False, t=level: self._pick(thinking=t))
            think_group.addAction(action)
        if not is_anthropic(p.base_url):  # Claude's effort is fixed per answer
            think_menu.addSeparator()
            cur_screen = fit_thinking(p.base_url, p.screen_thinking, p.model) if p.screen_thinking else ""
            scr_tag = cur_screen.title() if cur_screen else "Same"
            screen = style_menu(QMenu(f"Screen work: {scr_tag}", think_menu))
            think_menu.addMenu(screen)
            screen.setToolTip("Thinking used once an answer starts clicking and typing on screen: more thinking "
                              "costs more per step but misclicks and gives up less.")
            screen_group = QActionGroup(screen)
            screen_group.setExclusive(True)
            screen_levels = {"": "Same as chat"} | {lv: lv.title() for lv in thinking_levels(p.base_url, p.model)}
            for level, label in screen_levels.items():
                action = screen.addAction(label)
                action.setCheckable(True)
                action.setChecked(level == cur_screen)
                action.triggered.connect(lambda _c=False, t=level: self._pick(screen_thinking=t))
                screen_group.addAction(action)

        # 3. Approvals submenu (shows active mode inline, one exclusive radio group)
        yolo_on = bool(getattr(p, "yolo", False))
        approval_tag = "YOLO" if yolo_on else ("Auto" if p.auto else "Ask")
        approvals_menu = style_menu(QMenu(f"Approvals: {approval_tag}", menu))
        menu.addMenu(approvals_menu)
        modes = QActionGroup(approvals_menu)
        modes.setExclusive(True)
        ask = approvals_menu.addAction("Ask each time")
        ask.setCheckable(True)
        ask.setChecked(not p.auto and not yolo_on)
        ask.setToolTip("Every action that changes something asks you in the chat first.")
        ask.triggered.connect(lambda _c=False: self._pick(auto=False, yolo=False))
        modes.addAction(ask)
        auto = approvals_menu.addAction("Auto (reviewed)")
        auto.setCheckable(True)
        auto.setChecked(p.auto and not yolo_on)
        auto.setToolTip("Approves actions without asking. Project edits and memory notes run at once; everything "
                        "else is first checked by a reviewer call that sees only what you typed and the action, and "
                        "asks you when it does not plainly match your request. Stop cancels at any time.")
        auto.triggered.connect(lambda _c=False: self._pick(auto=True))
        modes.addAction(auto)
        yolo = approvals_menu.addAction("YOLO (never ask)")
        yolo.setCheckable(True)
        yolo.setChecked(yolo_on)
        yolo.setToolTip("Every approval is granted at once: edits, commands, clicks, MCP, secrets, links, installs. "
                        "No reviewer runs, so nothing double-checks an action against what you asked. Destructive "
                        "and untrusted actions still leave a card in the chat; everything else runs silently.")
        yolo.triggered.connect(lambda _c=False: self._pick(yolo=True))
        modes.addAction(yolo)

        # 4. Advanced submenu (helper model, plus Gemini-specific safeguard & cost controls)
        adv_menu = style_menu(QMenu("Advanced", menu))
        menu.addMenu(adv_menu)

        cur_helper = getattr(p, "helper_model", "")
        helper_tag = cur_helper if cur_helper else "Same"
        helper = style_menu(QMenu(f"Helper model: {helper_tag}".replace("&", "&&"), adv_menu))
        adv_menu.addMenu(helper)
        helper.setToolTip("Optional faster/cheaper model for auto-mode reviews, history compaction, trivial turns, and read-only sub-agents.")
        helper_group = QActionGroup(helper)
        helper_group.setExclusive(True)
        same_act = helper.addAction("Same as chat")
        same_act.setCheckable(True)
        same_act.setChecked(cur_helper == "")
        same_act.triggered.connect(lambda _c=False: self._pick(helper_model=""))
        helper_group.addAction(same_act)
        helper_choices: list[ModelInfo] = []
        seen_helper_ids: set[str] = set()
        if is_gemini(p.base_url):
            for hm in cached_gemini_helpers(p.base_url):
                if hm.id not in seen_helper_ids:
                    seen_helper_ids.add(hm.id)
                    helper_choices.append(hm)
        for m in models:
            if m.id not in seen_helper_ids:
                seen_helper_ids.add(m.id)
                helper_choices.append(m)
        if cur_helper and cur_helper not in seen_helper_ids:
            helper_choices.insert(0, ModelInfo(cur_helper))
        for m in helper_choices:
            label = self._menu_model_label(m)
            if is_gemini(p.base_url) and "flash" in m.id.lower():
                label += "  (cheap)"
            act = helper.addAction(label)
            act.setCheckable(True)
            act.setChecked(m.id == cur_helper)
            act.triggered.connect(lambda _c=False, mid=m.id: self._pick(helper_model=mid))
            helper_group.addAction(act)

        if is_gemini(p.base_url):
            cur_mode = getattr(p, "decision_mode", "balanced")
            dec_menu = style_menu(QMenu(f"Decision safeguard: {cur_mode.title()}", adv_menu))
            adv_menu.addMenu(dec_menu)
            dec_menu.setToolTip(
                "Uses Gemini's calibrated decision model (zero output tokens) to fast-review Auto mode actions "
                "and step down thinking/model on trivial turns. Automatically upgrades when newer decision models arrive."
            )
            mode_labels = {
                "off": "Off",
                "strict": "Strict (review + thinking only)",
                "balanced": "Balanced (recommended)",
                "autonomous": "Autonomous (wider fast-allow)",
            }
            mode_group = QActionGroup(dec_menu)
            mode_group.setExclusive(True)
            for dm in DECISION_MODES:
                act = dec_menu.addAction(mode_labels[dm])
                act.setCheckable(True)
                act.setChecked(dm == cur_mode)
                act.triggered.connect(lambda _c=False, m=dm: self._pick(decision_mode=m))
                mode_group.addAction(act)
            dec_menu.addSeparator()
            cur_dmod = getattr(p, "decision_model", "auto") or "auto"
            discovered = cached_decision_models(p.base_url) or (DEFAULT_DECISION_MODEL,)
            active_auto = resolve_decision_model(p.base_url, load_key(p.base_url) or "x", "auto")
            dmodel_group = QActionGroup(dec_menu)
            dmodel_group.setExclusive(True)
            auto_act = dec_menu.addAction(f"Model: Auto ({active_auto})")
            auto_act.setCheckable(True)
            auto_act.setChecked(cur_dmod == "auto")
            auto_act.triggered.connect(lambda _c=False: self._pick(decision_model="auto"))
            dmodel_group.addAction(auto_act)
            for dmid in discovered:
                d_act = dec_menu.addAction(f"Model: {dmid}")
                d_act.setCheckable(True)
                d_act.setChecked(cur_dmod == dmid)
                d_act.triggered.connect(lambda _c=False, mid=dmid: self._pick(decision_model=mid))
                dmodel_group.addAction(d_act)

            cur_tier = getattr(p, "gemini_tier", "standard")
            cost_menu = style_menu(QMenu(f"Cost && caching: {cur_tier.title()}", adv_menu))
            adv_menu.addMenu(cost_menu)
            cost_menu.setToolTip(
                "Gemini cost controls: Flex tier is 50% off all tokens (1-15 min off-peak queue, falls back to "
                "Standard if busy); Stateful caching chains turns via previous_interaction_id for 95% cache hits."
            )
            tier_labels = {
                "standard": "Tier: Standard (fast)",
                "flex": "Tier: Flex (50% off, slower queue)",
            }
            tier_group = QActionGroup(cost_menu)
            tier_group.setExclusive(True)
            for tier in GEMINI_TIERS:
                t_act = cost_menu.addAction(tier_labels[tier])
                t_act.setCheckable(True)
                t_act.setChecked(tier == cur_tier)
                t_act.triggered.connect(lambda _c=False, tv=tier: self._pick(gemini_tier=tv))
                tier_group.addAction(t_act)
            cost_menu.addSeparator()
            st_act = cost_menu.addAction("Stateful chaining (opt-in, text chats)")
            st_act.setCheckable(True)
            st_act.setChecked(bool(getattr(p, "gemini_stateful", False)))
            st_act.setToolTip("Opt-in: chains Gemini Interactions via previous_interaction_id. Leave off for screen/GUI tasks so stale screenshots prune immediately.")
            st_act.triggered.connect(lambda checked=False: self._pick(gemini_stateful=checked))

        menu.addSeparator()
        menu.addAction("Setup...").triggered.connect(lambda _c=False: self.show_setup())
        return menu

    def _pick(self, model: str | None = None, thinking: str | None = None, auto: bool | None = None,
              screen_thinking: str | None = None, helper_model: str | None = None,
              decision_mode: str | None = None, decision_model: str | None = None,
              gemini_tier: str | None = None, gemini_stateful: bool | None = None,
              yolo: bool | None = None) -> None:
        p = self._plugin
        if model is not None and valid_model(model):
            p.model = model
            self._gemini_chain = None
        if thinking in THINKING_LEVELS:
            p.thinking = thinking
        if auto is not None:
            p.auto = bool(auto)
            if auto:
                p.yolo = False  # the two hands-free modes are one choice; YOLO is the stricter override
        if yolo is not None:
            p.yolo = bool(yolo)
            if yolo:
                p.auto = False
        if screen_thinking == "" or screen_thinking in THINKING_LEVELS:
            p.screen_thinking = screen_thinking
        if helper_model == "" or (helper_model is not None and valid_model(helper_model)):
            p.helper_model = helper_model
        if decision_mode in DECISION_MODES:
            p.decision_mode = decision_mode
        if decision_model == "auto" or (decision_model is not None and valid_model(decision_model)):
            p.decision_model = decision_model
        if gemini_tier in GEMINI_TIERS:
            p.gemini_tier = gemini_tier
        if gemini_stateful is not None:
            p.gemini_stateful = bool(gemini_stateful)
            if not p.gemini_stateful:
                self._gemini_chain = None
        self._refresh_title()
        self.remote_changed.emit()

    def _leave_setup_if_ok(self) -> None:
        if self._stack.currentIndex() == 1 and self._ready():
            self._stack.setCurrentIndex(0)
            self._panel.setVisible(bool(self._history))
            self._relayout()
            self._draft.setFocus()
