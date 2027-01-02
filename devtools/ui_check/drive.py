"""Drive Home Assistant's own frontend like a user, assert its Korean texts and keep screenshots."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

from playwright.sync_api import (
    APIRequestContext,
    Locator,
    Page,
    ViewportSize,
    expect,
    sync_playwright,
)
from wallpad import RESEND

USER, PASSWORD = "verifier", "synthetic-pass-123"
HOST = "127.0.0.1"
# A second converter reaches the same synthetic wallpad under another loopback name.
SECOND_HOST = "localhost"
SECOND_NAME = "둘째 변환기"
PARENT = "코콤 월패드"
THERMOSTAT = "난방"
DEVICES = (PARENT, "일괄소등", THERMOSTAT, "에어컨", "환기", "엘리베이터", "움직임 감지기", "공기질")
THERMOSTAT_ENTITIES = ("0-0", "1-0", "보일러 오류코드 0-0", "보일러 오류코드 1-0")
# The captured thermostat reports carry a current temperature of 20 degrees (wallpad.py).
CURRENT_TEMPERATURE = re.compile(r"현재 온도:\s*20\s*°C")
ENTITY_COUNT = 21  # 20 decoded from the synthetic frames and the connectivity sensor
LISTED_ENTITIES = ("호출 0-0", "호출 상태 0-0", "방향 0-0", "현관 0-0", "CO2 0-0", "2-0", "255-0")
CONVERTER_LIST = "설정할 변환기를 고르거나 변환기를 추가하세요."
ADD_CONVERTER = "변환기 추가"
DISABLE_CONVERTER = "이 변환기 비활성화"
REMOVE_CONVERTER = "이 변환기 삭제"
CONVERTER_FORM = "변환기의 이름과 주소, 연결된 장치, 통신 및 난방 표시 설정을 변경하세요."
CONNECTED_DEVICES = "연결된 장치"
VIRTUAL_GASVALVE = "가스밸브 가상 단말기"
DEVICE_LABELS = (
    "조명", "콘센트", "난방", "에어컨", "환기", "가스밸브", VIRTUAL_GASVALVE, "엘리베이터", "현관 움직임 감지기", "공기질 센서",
)
VIRTUAL_MASTER = "자동소화장치 연동 차단기 릴레이"
VIRTUAL_CUT_RELAY = "인덕션 차단 릴레이"
VIRTUAL_CUT_ON = "차단 릴레이가 켜지면 차단"
VIRTUAL_WITH_GASVALVE = "가스밸브 가상 단말기는 가스밸브와 함께 선택할 수 없습니다."
CONNECTED_DEVICE_LABEL = re.compile(r"^\s*" + re.escape(CONNECTED_DEVICES))
NO_CONNECTED_DEVICES = "연결된 장치를 하나 이상 선택하세요."
VENTILATION_KEY = "7-0_0-0"
LIVING_THERMOSTAT_KEY = "5-0_0-0"
CUTOFF_OPTION = "조명 명령 후 일괄소등 해제 추가 송신"
ACK_WAIT = "단말기 확인 응답 대기"
REPORT_WAIT = "단말기 상태 보고 대기"
BOILER_OPTION = "난방 희망온도 표시 유지"
BOILER_POWER = "보일러 순간 소비 전력"
BOILER_HEATING = "보일러 난방 상태"
BOILER_ERROR = "이 항목에 맞는 센서 엔티티를 선택하세요."
PREVIEW_POWER = ("검증 보일러 전력", "sensor.kocom_preview_boiler_power")
PREVIEW_HEATING = ("검증 보일러 난방", "binary_sensor.kocom_preview_boiler_heating")
ACK_WAIT_ERROR = "확인 응답 대기 시간은 0.5초부터 3초 사이로 입력하세요."
PORT_ERROR = "TCP 포트는 1부터 65535 사이의 값으로 입력하세요."
SEARCH = "공기질"
UNRELATED_ROW = "보일러 오류코드 1-0"  # visible in the entity list until the search filters it out
WAIT_MS = 30_000
DESKTOP: ViewportSize = {"width": 1440, "height": 900}
PHONE: ViewportSize = {"width": 390, "height": 844}
ADD_INTEGRATION = re.compile(r"통합 ?구성 ?요소 추가")


class StepError(RuntimeError):
    """A browser step did not reach its screen or a named text was not visible."""


def _post(
    api: APIRequestContext,
    path: str,
    *,
    data: dict[str, object] | None = None,
    form: dict[str, str | float | bool] | None = None,
    token: str | None = None,
) -> dict[str, object]:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    if form is not None:
        response = api.post(path, form=form, headers=headers, timeout=WAIT_MS)
    else:
        response = api.post(path, data=data or {}, headers=headers, timeout=WAIT_MS)
    if not response.ok:
        raise StepError(f"onboarding: POST {path} answered {response.status}")
    body = response.json() if response.body() else {}
    return body if isinstance(body, dict) else {}


def onboard(api: APIRequestContext, base: str) -> None:
    """Create the first user and finish onboarding so the frontend shows its login page."""
    client = base + "/"
    user = _post(
        api,
        "/api/onboarding/users",
        data={
            "client_id": client,
            "name": "검증 사용자",
            "username": USER,
            "password": PASSWORD,
            "language": "ko",
        },
    )
    token = _post(
        api,
        "/auth/token",
        form={
            "grant_type": "authorization_code",
            "code": str(user["auth_code"]),
            "client_id": client,
        },
    )
    access = str(token["access_token"])
    for step in ("core_config", "analytics"):
        _post(api, f"/api/onboarding/{step}", token=access)
    _post(
        api,
        "/api/onboarding/integration",
        data={"client_id": client, "redirect_uri": base + "/?auth_callback=1"},
        token=access,
    )


def see(locator: Locator, text: str, screen: str) -> None:
    """Fail the step with the text in the reason unless it becomes visible within 30 s."""
    try:
        expect(locator.filter(visible=True).first).to_be_visible(timeout=WAIT_MS)
    except AssertionError as err:
        raise StepError(f"{screen}: '{text}' not visible") from err


def unseen(locator: Locator, text: str, screen: str) -> None:
    """Fail the step with the text in the reason unless no match is visible within 30 s."""
    try:
        expect(locator.filter(visible=True)).to_have_count(0, timeout=WAIT_MS)
    except AssertionError as err:
        raise StepError(f"{screen}: '{text}' still visible") from err


def kept(field: Locator, value: str, label: str, screen: str) -> None:
    """Fail the step unless the field still holds the value the user typed, within 30 s."""
    try:
        expect(field).to_have_value(value, timeout=WAIT_MS)
    except AssertionError as err:
        raise StepError(
            f"{screen}: {label} holds '{field.input_value()}' instead of '{value}'"
        ) from err


def see_text(page: Page, text: str, screen: str, *, exact: bool = False) -> None:
    see(page.get_by_text(text, exact=exact), text, screen)


def see_field_value(page: Page, label: str, value: str, screen: str) -> None:
    """Wait until a visible field labelled `label` holds `value` (editable device names)."""
    deadline = time.monotonic() + WAIT_MS / 1000
    while time.monotonic() < deadline:
        for box in page.get_by_role("textbox", name=label).all():
            if box.is_visible() and box.input_value() == value:
                return
        page.wait_for_timeout(500)
    raise StepError(f"{screen}: '{value}' not visible")


class Shots:
    def __init__(self, out: Path) -> None:
        self.out = out

    def take(self, page: Page, name: str) -> None:
        page.wait_for_timeout(1000)
        page.screenshot(path=str(self.out / f"{name}.png"), full_page=True)


def accept_http_config(page: Page) -> None:
    """Confirm HA's new-HTTP-settings dialog when it appears; skip it otherwise."""
    title = page.get_by_text("새 HTTP 서버 구성 확인")
    try:
        title.wait_for(timeout=8000)
    except Exception:
        return
    page.get_by_role("button", name="확인", exact=True).click()
    title.wait_for(state="hidden", timeout=WAIT_MS)


def keyboard_reach(page: Page, target: Locator, *, reverse: bool = False) -> None:
    """Reach a native control through the dialog's keyboard order."""
    # The settings form holds five entity pickers; a wrap around the whole dialog stays in bounds.
    for _ in range(40):
        page.keyboard.press("Shift+Tab" if reverse else "Tab")
        if target.evaluate("element => element.matches(':focus')"):
            expect(target).to_be_focused()
            assert target.evaluate("element => element.matches(':focus-visible')")
            return
    raise StepError("settings: keyboard could not reach the native control")


def contained_focus(
    dialog: Locator, phase: str, *, allow_browser_boundary: bool = False
) -> str:
    """Distinguish composed modal focus from a native outside-document boundary."""
    result = dialog.evaluate("""dialog => {
        let active = document.activeElement;
        while (active?.shadowRoot?.activeElement) active = active.shadowRoot.activeElement;
        const nativeModal = dialog instanceof HTMLDialogElement && dialog.open && dialog.matches(':modal');
        const path = [];
        let contained = false;
        for (let node = active; node; node = node.assignedSlot || node.parentNode || node.host) {
            path.push(node.nodeName);
            if (node === dialog) {
                contained = true;
                break;
            }
        }
        return {contained, path, focused: document.hasFocus(), nativeModal};
    }""")
    application_focus = result["contained"] and result["focused"] and result["nativeModal"]
    browser_boundary = (
        allow_browser_boundary
        and result["nativeModal"]
        and not result["focused"]
        and result["path"] == ["BODY", "HTML", "#document"]
    )
    category = "application" if application_focus else "browser_boundary" if browser_boundary else "invalid"
    print("Settings focus observation: " + json.dumps({"phase": phase, "category": category, **result}))
    assert application_focus or browser_boundary, f"settings {phase}: focus escaped the modal dialog: {result}"
    return category


def settings_captures(page: Page, shots: Shots, desktop: str, phone: str) -> None:
    for viewport, name in ((DESKTOP, desktop), (PHONE, phone)):
        page.set_viewport_size(viewport)
        expect(page.get_by_role("checkbox", name=CUTOFF_OPTION)).to_be_visible()
        shots.take(page, name)
    page.set_viewport_size(DESKTOP)


def connected_device_field(flow: Locator, *, ventilation: bool = True) -> Locator:
    # The frontend renders a list-mode label as a bare text node before the checkboxes
    # (ha-selector-select), so the label is read from the field's own text, not an element.
    field = flow.locator("ha-selector-select").filter(has_text=CONNECTED_DEVICE_LABEL)
    see(field, CONNECTED_DEVICES, "connected devices")
    expect(field).to_have_count(1)
    expect(field).to_have_text(CONNECTED_DEVICE_LABEL)
    # Each option label is the light-DOM text of its ha-checkbox, not a separate element.
    expect(field.locator("ha-checkbox").filter(visible=True)).to_have_text(DEVICE_LABELS)
    checkboxes = field.get_by_role("checkbox")
    expect(checkboxes).to_have_count(len(DEVICE_LABELS))
    for index, label in enumerate(DEVICE_LABELS):
        expect(checkboxes.nth(index)).to_have_accessible_name(label)
        # The virtual gas valve is never part of the default selection.
        expect(checkboxes.nth(index)).to_be_checked(
            checked=label != VIRTUAL_GASVALVE and (ventilation or label != "환기")
        )
    return field


def show_connected_device_choices(field: Locator) -> None:
    # The label is the field's first line, so the field's top edge in view shows the label.
    field.evaluate("element => element.scrollIntoView({block: 'start'})")
    if not field.evaluate("element => { const top = element.getBoundingClientRect().top;"
                          " return top >= 0 && top < window.innerHeight; }"):
        raise StepError(f"connected devices: '{CONNECTED_DEVICES}' not in the viewport")
    expect(field.get_by_role("checkbox").last).to_be_in_viewport()


def fixture_entity_ids(page: Page, *keys: str) -> list[str]:
    return page.evaluate("""async keys => {
        const hass = document.querySelector('home-assistant').hass;
        const entries = await hass.callWS({type: 'config/entity_registry/list'});
        return keys.map(key => {
            // A lasting id that is no address follows the device in each unique id.
            const matches = entries.filter(entry => entry.platform === 'kocom_wallpad'
                && entry.unique_id.startsWith(`${key}:`));
            if (matches.length !== 1) throw new Error(`Expected one synthetic registry row for ${key}`);
            const id = matches[0].unique_id.slice(key.length + 1);
            if (!/^[0-9a-f]{32}$/.test(id)) throw new Error(`${key} has no lasting id`);
            return matches[0].entity_id;
        });
    }""", list(keys))


def select_boiler_source(
    page: Page, flow: Locator, label: str, source: tuple[str, str]
) -> None:
    """Select a real fixture entity through Home Assistant's entity picker."""
    picker = flow.locator("ha-entity-picker").filter(has_text=label)
    trigger = picker.locator("ha-picker-field button").first
    expect(trigger).to_be_visible()
    keyboard_reach(page, trigger)
    trigger.click()
    combo = picker.locator("ha-picker-combo-box")
    expect(combo).to_have_count(1)
    name, entity_id = source
    option = page.get_by_text(name, exact=True).filter(visible=True)
    see(option, entity_id, "boiler entity picker")
    option.first.click()
    expect(picker).to_contain_text(name)
    # The phone layout opens a modal bottom sheet; keyboard focus stays trapped
    # in it until its closing animation removes the combo box.
    expect(combo).to_have_count(0, timeout=WAIT_MS)


def assert_boiler_sources(flow: Locator) -> None:
    for label, (name, _) in ((BOILER_POWER, PREVIEW_POWER), (BOILER_HEATING, PREVIEW_HEATING)):
        picker = flow.locator("ha-entity-picker").filter(has_text=label)
        expect(picker).to_contain_text(name)


def reconfigure_settings(page: Page, base: str, shots: Shots, wallpad_port: int) -> None:
    """Validate, save and cancel changes to the native settings at both sizes."""
    page.goto(base + "/config/integrations/integration/kocom_wallpad")
    see_text(page, f"{len(DEVICES)}개 기기", "reconfigure integration")
    (cutoff_entity_id,) = fixture_entity_ids(page, "2-255_0-0")
    cutoff = page.evaluate("""entityId => {
        const state = document.querySelector('home-assistant').hass.states[entityId];
        return {entity_id: entityId, state: state?.state, friendly_name: state?.attributes.friendly_name};
    }""", cutoff_entity_id)
    print("Settings availability target: " + json.dumps(cutoff, ensure_ascii=False))
    page.wait_for_function("""ids => {
        const states = document.querySelector('home-assistant').hass.states;
        return ids.every(id => states[id] && !['unknown', 'unavailable'].includes(states[id].state));
    }""", arg=[PREVIEW_POWER[1], PREVIEW_HEATING[1]], timeout=WAIT_MS)
    flow = page.locator("dialog-data-entry-flow")
    checkbox = flow.get_by_role("checkbox", name=CUTOFF_OPTION)
    hold = flow.get_by_role("checkbox", name=BOILER_OPTION)
    ack = flow.get_by_role("spinbutton", name=ACK_WAIT)
    report = flow.get_by_role("spinbutton", name=REPORT_WAIT)

    def open_list() -> tuple[Locator, Locator]:
        trigger = page.locator("ha-config-entry-row").get_by_role("button", name="메뉴", exact=True).first
        see(trigger, "메뉴", "reconfigure")
        trigger.focus()
        trigger.press("Enter")
        action = page.get_by_role("menuitem", name="재구성", exact=True)
        see(action, "재구성", "reconfigure menu")
        # Native dropdowns keep their own active item; navigate that item
        # instead of sending Enter directly to an unfocused menu locator.
        # Each key waits for the menu to settle; an early key can leave the
        # active item elsewhere when Enter lands (observed: 다시 로드 activated).
        focused = "element => element.matches(':focus-within')"
        for _ in range(20):
            page.wait_for_timeout(150)
            if action.evaluate(focused):
                page.wait_for_timeout(150)
                if action.evaluate(focused):
                    break
                continue
            page.keyboard.press("ArrowDown")
        else:
            raise StepError("reconfigure menu: keyboard could not reach 재구성")
        page.keyboard.press("Enter")
        see(flow.get_by_text(CONVERTER_LIST, exact=True), CONVERTER_LIST, "converter list")
        expect(flow.get_by_role("radio", name=f"변환기 1 ({HOST})", exact=True)).to_be_checked()
        expect(flow.get_by_role("radio", name=ADD_CONVERTER, exact=True)).not_to_be_checked()
        return page.get_by_role("dialog").filter(visible=True).last, trigger

    def open_settings(
        ack_value: str = "1", report_value: str = "5", *, ventilation: bool = True,
    ) -> tuple[Locator, Locator]:
        listed, trigger = open_list()
        contained_focus(listed, "converter list")
        submit(listed)
        see(checkbox, CUTOFF_OPTION, "reconfigure")
        field = connected_device_field(flow, ventilation=ventilation)
        if not field.evaluate(
            "(field, cutoff) => field.getBoundingClientRect().top < cutoff.getBoundingClientRect().top",
            checkbox.element_handle(),
        ):
            raise StepError("reconfigure: connected devices should be the first field")
        dialog = page.get_by_role("dialog").filter(visible=True).last
        # Home Assistant replaces the pressed button when the next step opens; the next key enters the form.
        page.keyboard.press("Tab")
        contained_focus(dialog, "entry")
        expect(flow.locator("ha-entity-picker")).to_have_count(5)
        expect(flow.get_by_role("spinbutton")).to_have_count(3)
        kept(flow.get_by_role("textbox", name="변환기 이름"), "변환기 1", "변환기 이름", "reconfigure")
        kept(flow.get_by_role("textbox", name="호스트"), HOST, "호스트", "reconfigure")
        kept(flow.get_by_role("spinbutton", name="포트"), str(wallpad_port), "포트", "reconfigure")
        # The only converter cannot be deleted.
        expect(flow.get_by_role("checkbox", name=DISABLE_CONVERTER)).to_have_count(0)
        expect(flow.get_by_role("checkbox", name=REMOVE_CONVERTER)).to_have_count(0)
        kept(ack, ack_value, ACK_WAIT, "reconfigure")
        kept(report, report_value, REPORT_WAIT, "reconfigure")
        # Native modal navigation may reach an outside-document boundary;
        # the next real key must return to the modal, never its webpage background.
        for key in ("Tab", "Shift+Tab"):
            needs_return = False
            for index in range(8):
                page.keyboard.press(key)
                category = contained_focus(dialog, f"{key} {index + 1}", allow_browser_boundary=True)
                if needs_return:
                    assert category == "application", "settings: keyboard did not return to the modal"
                needs_return = category == "browser_boundary"
            if needs_return:
                page.keyboard.press(key)
                contained_focus(dialog, f"{key} return")
        keyboard_reach(page, checkbox)
        contained_focus(dialog, "checkbox keyboard target")
        page.keyboard.press("Tab")
        expect(ack).to_be_focused()
        contained_focus(dialog, "acknowledgement wait keyboard target")
        page.keyboard.press("Tab")
        expect(report).to_be_focused()
        contained_focus(dialog, "report wait keyboard target")
        keyboard_reach(page, checkbox, reverse=True)
        return dialog, trigger

    def submit(dialog: Locator) -> None:
        button = flow.get_by_role("button", name=re.compile("^(확인|제출)$"))
        keyboard_reach(page, button)
        contained_focus(dialog, "submit Enter activation")
        button.press("Enter")

    def close(dialog: Locator, trigger: Locator) -> None:
        """Leave the converter form; Core protects it from Escape once the list was answered."""
        button = flow.get_by_role("button", name="닫기", exact=True)
        keyboard_reach(page, button)
        contained_focus(dialog, "native Close Enter activation")
        button.press("Enter")
        expect(dialog).not_to_be_visible()
        expect(trigger).to_be_focused()

    def save(dialog: Locator) -> None:
        submit(dialog)
        # Wait for the response before inspecting a possible native success page.
        expect(flow.get_by_role("checkbox", name=CUTOFF_OPTION)).not_to_be_visible(timeout=WAIT_MS)
        finish = flow.get_by_role("button", name=re.compile("^(완료|닫기)$")).filter(visible=True)
        if finish.count():
            finish.last.click()
        expect(dialog).not_to_be_visible(timeout=WAIT_MS)
        page.wait_for_function("""entityId => {
            const state = document.querySelector('home-assistant').hass.states[entityId];
            return state && state.state !== 'unavailable' && state.state !== 'unknown';
        }""", arg=cutoff_entity_id, timeout=WAIT_MS)
        state = page.evaluate("""entityId => {
            const state = document.querySelector('home-assistant').hass.states[entityId];
            return {entity_id: entityId, state: state.state, friendly_name: state.attributes.friendly_name};
        }""", cutoff_entity_id)
        print("Settings availability after reload: " + json.dumps(state, ensure_ascii=False))

    # Validate the default form, save new settings, and restore the defaults at each size.
    for viewport in (DESKTOP, PHONE):
        page.set_viewport_size(viewport)
        dialog, _trigger = open_settings()
        width = viewport["width"]
        expect(checkbox).not_to_be_checked()
        expect(hold).not_to_be_checked()
        show_connected_device_choices(connected_device_field(flow))
        shots.take(page, f"17-reconfigure-form-{width}")
        expect(checkbox).to_be_focused()
        contained_focus(dialog, "checkbox Space activation")
        checkbox.press("Space")
        expect(checkbox).to_be_checked()
        ack.fill("0.4")
        report.fill("6.5")
        submit(dialog)
        error = flow.get_by_text(ACK_WAIT_ERROR, exact=True)
        see(error, ACK_WAIT_ERROR, "reconfigure with 0.4 s")
        # The native form renders a field's error as an alert directly above that field.
        adjacent = error.filter(visible=True).first.evaluate("""(alert, field) => {
            const up = node => node.parentElement || node.getRootNode().host || null;
            const chain = node => { const nodes = []; for (; node; node = up(node)) nodes.push(node); return nodes; };
            const fieldChain = chain(field);
            const alertChain = chain(alert);
            const common = alertChain.find(node => fieldChain.includes(node));
            const alertTop = alertChain[alertChain.indexOf(common) - 1];
            const fieldTop = fieldChain[fieldChain.indexOf(common) - 1];
            const alertBox = alert.getBoundingClientRect(), fieldBox = field.getBoundingClientRect();
            return Boolean(alertTop && fieldTop && alertTop.nextElementSibling === fieldTop
                && alertBox.bottom <= fieldBox.top);
        }""", ack.element_handle())
        if not adjacent:
            raise StepError("reconfigure: the range error is not directly above the acknowledgement wait")
        kept(ack, "0.4", ACK_WAIT, "reconfigure after the range error")
        kept(report, "6.5", REPORT_WAIT, "reconfigure after the range error")
        expect(checkbox).to_be_checked()
        shots.take(page, f"17-reconfigure-error-{width}")
        ack.fill("1.5")
        keyboard_reach(page, hold)
        hold.press("Space")
        expect(hold).to_be_checked()
        # Opting out keeps valid selections for the next visit. Clear them
        # through the native controls to exercise recovery at each viewport.
        for label, (name, _) in ((BOILER_POWER, PREVIEW_POWER), (BOILER_HEATING, PREVIEW_HEATING)):
            picker = flow.locator("ha-entity-picker").filter(has_text=label)
            clear = picker.locator("ha-icon-button.clear button")
            if clear.count():
                clear.click()
                expect(picker).not_to_contain_text(name)
        submit(dialog)
        see(flow.get_by_text(BOILER_ERROR, exact=True).first, BOILER_ERROR, "boiler source error")
        shots.take(page, f"17-boiler-source-error-{width}")
        select_boiler_source(page, flow, BOILER_POWER, PREVIEW_POWER)
        select_boiler_source(page, flow, BOILER_HEATING, PREVIEW_HEATING)
        assert_boiler_sources(flow)
        save(dialog)
        dialog, trigger = open_settings("1.5", "6.5")
        expect(checkbox).to_be_checked()
        expect(hold).to_be_checked()
        assert_boiler_sources(flow)
        shots.take(page, f"17-reconfigure-on-{width}")
        hold.scroll_into_view_if_needed()
        shots.take(page, f"17-boiler-saved-{width}")
        keyboard_reach(page, checkbox, reverse=True)
        expect(checkbox).to_be_focused()
        contained_focus(dialog, "checkbox Space activation before cancel")
        checkbox.press("Space")
        expect(checkbox).not_to_be_checked()
        ack.fill("2")
        report.fill("7")
        page.keyboard.press("Escape")
        # Core protects dirty forms from accidental Escape dismissal.
        expect(dialog).to_be_visible()
        expect(checkbox).not_to_be_checked()
        close(dialog, trigger)
        # The unchanged first step still closes on Escape.
        listed, trigger = open_list()
        page.keyboard.press("Escape")
        expect(listed).not_to_be_visible()
        expect(trigger).to_be_focused()
        dialog, trigger = open_settings("1.5", "6.5")
        expect(checkbox).to_be_checked()  # Closing discarded the unsaved local change.
        close(dialog, trigger)
        dialog, _trigger = open_settings("1.5", "6.5")
        expect(checkbox).to_be_checked()
        expect(checkbox).to_be_focused()
        contained_focus(dialog, "checkbox Space activation")
        checkbox.press("Space")
        expect(checkbox).not_to_be_checked()
        keyboard_reach(page, hold)
        hold.press("Space")
        expect(hold).not_to_be_checked()
        ack.fill("1")
        report.fill("5")
        save(dialog)
        dialog, trigger = open_settings()
        expect(checkbox).not_to_be_checked()
        expect(hold).not_to_be_checked()
        shots.take(page, f"18-reconfigure-off-{width}")
        close(dialog, trigger)
    page.set_viewport_size(DESKTOP)

    dialog, _trigger = open_settings()
    boxes = connected_device_field(flow).get_by_role("checkbox")
    # The checkbox's check icon intercepts pointer clicks, so options toggle by keyboard.
    for box, label in zip(boxes.all(), DEVICE_LABELS, strict=True):
        if label != VIRTUAL_GASVALVE:
            box.press("Space")
        expect(box).not_to_be_checked()
    submit(dialog)
    see(flow.get_by_text(NO_CONNECTED_DEVICES, exact=True), NO_CONNECTED_DEVICES, "empty device selection")
    for box in boxes.all():
        expect(box).not_to_be_checked()
    flow.get_by_role("button", name="닫기", exact=True).click()
    expect(dialog).not_to_be_visible()

    # The virtual gas valve shows its three fields and refuses the real gas valve beside it.
    dialog, _trigger = open_settings()
    virtual = connected_device_field(flow).get_by_role("checkbox").nth(DEVICE_LABELS.index(VIRTUAL_GASVALVE))
    virtual.press("Space")
    expect(virtual).to_be_checked()
    for label in (VIRTUAL_MASTER, VIRTUAL_CUT_RELAY):
        see(flow.locator("ha-entity-picker").filter(has_text=label), label, "virtual gas valve fields")
    cut_on = flow.get_by_role("checkbox", name=VIRTUAL_CUT_ON)
    see(cut_on, VIRTUAL_CUT_ON, "virtual gas valve fields")
    expect(cut_on).to_be_checked()
    submit(dialog)
    combination = flow.get_by_text(VIRTUAL_WITH_GASVALVE, exact=True)
    see(combination, VIRTUAL_WITH_GASVALVE, "virtual gas valve with gas valve")
    expect(virtual).to_be_checked()
    combination.filter(visible=True).first.scroll_into_view_if_needed()
    shots.take(page, "19-reconfigure-virtual-gasvalve-error-1440")
    flow.get_by_role("button", name="닫기", exact=True).click()
    expect(dialog).not_to_be_visible()

    fan_id, thermostat_id = fixture_entity_ids(page, VENTILATION_KEY, LIVING_THERMOSTAT_KEY)
    before = page.evaluate("id => document.querySelector('home-assistant').hass.states[id].last_changed", thermostat_id)
    dialog, _trigger = open_settings()
    ventilation_index = DEVICE_LABELS.index("환기")
    connected_device_field(flow).get_by_role("checkbox").nth(ventilation_index).press("Space")
    save(dialog)
    dialog, _trigger = open_settings(ventilation=False)
    page.wait_for_function("""([id, before]) => {
        const state = document.querySelector('home-assistant').hass.states[id];
        return state && !['unknown', 'unavailable'].includes(state.state) && state.last_changed !== before;
    }""", arg=[thermostat_id, before], timeout=WAIT_MS)
    # Wait for the next complete fixture burst after seeing a live thermostat on the new gateway.
    page.wait_for_timeout(RESEND * 1000)
    assert fixture_entity_ids(page, VENTILATION_KEY, LIVING_THERMOSTAT_KEY) == [fan_id, thermostat_id]
    assert page.evaluate("""([fanId, thermostatId]) => {
        const states = document.querySelector('home-assistant').hass.states;
        const fan = states[fanId], thermostat = states[thermostatId];
        return thermostat && !['unknown', 'unavailable'].includes(thermostat.state)
            && (!fan || (fan.state === 'unavailable' && fan.attributes.restored === true));
    }""", [fan_id, thermostat_id]), "reconfigure: the retained ventilation row is still provided or the control is not live"
    field = connected_device_field(flow, ventilation=False)
    show_connected_device_choices(field)
    shots.take(page, "19-reconfigure-ventilation-off-1440")
    field.get_by_role("checkbox").nth(ventilation_index).press("Space")
    save(dialog)
    page.wait_for_function(
        "id => document.querySelector('home-assistant').hass.states[id]?.state === 'on'",
        arg=fan_id, timeout=WAIT_MS,
    )

    # A second converter: the list names both, its form offers the deletion, the devices stay the same.
    dialog, _trigger = open_list()
    choice = flow.get_by_role("radio", name=ADD_CONVERTER, exact=True)
    choice.click()
    expect(choice).to_be_checked()
    submit(dialog)
    name_box = flow.get_by_role("textbox", name="변환기 이름")
    see(name_box, "변환기 이름", "converter add")
    name_box.fill(SECOND_NAME)
    flow.get_by_role("textbox", name="호스트").fill(SECOND_HOST)
    flow.get_by_role("spinbutton", name="포트").fill(str(wallpad_port))
    shots.take(page, "20-converter-add-1440")
    save(dialog)
    dialog, _trigger = open_list()
    choice = flow.get_by_role("radio", name=f"{SECOND_NAME} ({SECOND_HOST})", exact=True)
    for viewport in (DESKTOP, PHONE):
        page.set_viewport_size(viewport)
        expect(choice).to_be_visible()
        shots.take(page, f"21-converter-list-{viewport['width']}")
    choice.click()
    expect(choice).to_be_checked()
    submit(dialog)
    disable = flow.get_by_role("checkbox", name=DISABLE_CONVERTER)
    see(disable, DISABLE_CONVERTER, "converter form")
    expect(disable).not_to_be_checked()
    remove = flow.get_by_role("checkbox", name=REMOVE_CONVERTER)
    see(remove, REMOVE_CONVERTER, "converter form")
    expect(remove).not_to_be_checked()
    kept(flow.get_by_role("textbox", name="변환기 이름"), SECOND_NAME, "변환기 이름", "converter form")
    for viewport in (PHONE, DESKTOP):
        page.set_viewport_size(viewport)
        flow.get_by_text(CONVERTER_FORM, exact=True).scroll_into_view_if_needed()
        shots.take(page, f"22-converter-form-{viewport['width']}")
        remove.scroll_into_view_if_needed()
        expect(remove).to_be_in_viewport()
        shots.take(page, f"22-converter-form-delete-{viewport['width']}")
    sensors = page.evaluate("""names => {
        const states = Object.values(document.querySelector('home-assistant').hass.states);
        return names.map(name => states.find(state => state.entity_id.startsWith('binary_sensor.')
            && state.attributes.friendly_name?.endsWith(name + ' 연결 상태')).entity_id);
    }""", ["변환기 1", SECOND_NAME])
    disable.press("Space")
    expect(disable).to_be_checked()
    save(dialog)

    def wait_for_connectivity(second: str) -> None:
        page.wait_for_function("""([first, second, expected]) => {
            const states = document.querySelector('home-assistant').hass.states;
            return states[first]?.state === 'on' && states[second]?.state === expected;
        }""", arg=[*sensors, second], timeout=WAIT_MS)

    wait_for_connectivity("unavailable")
    dialog, _trigger = open_list()
    choice = flow.get_by_role("radio", name=f"{SECOND_NAME} ({SECOND_HOST}, 비활성화됨)", exact=True)
    expect(choice).to_be_visible()
    shots.take(page, "22-converter-disabled-list-1440")
    choice.click()
    submit(dialog)
    expect(disable).to_be_checked()
    disable.press("Space")
    expect(disable).not_to_be_checked()
    save(dialog)
    wait_for_connectivity("on")
    page.goto(base + "/config/integrations/integration/kocom_wallpad")
    see_text(page, f"{len(DEVICES)}개 기기", "integration page with two converters")
    see_text(page, f"{ENTITY_COUNT + 1}개 엔티티", "integration page with two converters")
    shots.take(page, "23-integration-two-converters")
    # The integration's name repeats the device's in every row of the lists, so its page opens by id.
    device_id = page.evaluate("""name => Object.values(
        document.querySelector('home-assistant').hass.devices).find(device => device.name === name).id
    """, PARENT)
    page.goto(f"{base}/config/devices/device/{device_id}")
    for name in ("변환기 1", SECOND_NAME):
        see_text(page, f"{name} 연결 상태", "wallpad device page", exact=True)
    shots.take(page, "24-wallpad-device")


def steps(page: Page, base: str, shots: Shots, wallpad_port: int) -> None:
    page.goto(base + "/")
    user = page.get_by_label("사용자 이름")
    password = page.locator('input[type="password"]')
    see(user, "사용자 이름", "login")
    see(password, "비밀번호", "login")
    user.fill(USER)
    password.fill(PASSWORD)
    shots.take(page, "00-login")
    page.get_by_role("button", name="로그인").click()
    page.wait_for_url(lambda url: "auth" not in url, timeout=WAIT_MS)
    see_text(page, "설정", "home", exact=True)
    shots.take(page, "01-home")

    page.goto(base + "/config/integrations/dashboard")
    add = page.get_by_role("button", name=ADD_INTEGRATION)
    see(add, "통합 구성 요소 추가", "integrations")
    accept_http_config(page)
    shots.take(page, "02-integrations")

    add.click()
    page.wait_for_timeout(1500)
    page.keyboard.type("Kocom")
    see_text(page, "Kocom Wallpad", "integration search")
    shots.take(page, "03-search")
    page.get_by_text("Kocom Wallpad").filter(visible=True).first.click()

    screen = "config flow user step"
    see_text(page, "장치의 주소와 포트를 입력하세요.", screen)
    host = page.get_by_role("textbox", name="호스트")
    port = page.get_by_role("spinbutton", name="포트")
    see(host, "호스트", screen)
    see(port, "포트", screen)
    # The frontend replaces the host's description with its "필수" error when the empty field
    # loses focus (observed in a failed run), so the host is filled before the description is read.
    host.fill(HOST)
    see_text(page, "시리얼 통신인 경우 호스트에 입력하고 포트는 무시하세요.", screen)
    flow = page.locator("dialog-data-entry-flow")
    for viewport in (DESKTOP, PHONE):
        page.set_viewport_size(viewport)
        field = connected_device_field(flow)
        port.focus()
        for device_box in field.get_by_role("checkbox").all():
            keyboard_reach(page, device_box)
        show_connected_device_choices(field)
        shots.take(page, f"04-setup-connected-devices-{viewport['width']}")
    page.set_viewport_size(DESKTOP)
    checkbox = page.get_by_role("checkbox", name=CUTOFF_OPTION)
    see(checkbox, CUTOFF_OPTION, screen)
    expect(checkbox).not_to_be_checked()
    port.focus()
    keyboard_reach(page, checkbox)
    checkbox.press("Space")
    expect(checkbox).to_be_checked()
    port.fill("0")
    page.get_by_role("button", name=re.compile("^(확인|제출)$")).click()
    see_text(page, PORT_ERROR, f"{screen} with port 0")
    # The form keeps what was typed after an error, so only the port is corrected.
    kept(host, HOST, "호스트", f"{screen} after the port error")
    kept(port, "0", "포트", f"{screen} after the port error")
    expect(checkbox).to_be_checked()
    settings_captures(page, shots, "04-flow-port-error", "04-flow-port-error-390")
    port.fill(str(wallpad_port))
    port.focus()
    keyboard_reach(page, checkbox, reverse=True)
    checkbox.press("Space")
    expect(checkbox).not_to_be_checked()
    hold = flow.get_by_role("checkbox", name=BOILER_OPTION)
    expect(hold).not_to_be_checked()
    keyboard_reach(page, hold)
    hold.press("Space")
    expect(hold).to_be_checked()
    page.get_by_role("button", name=re.compile("^(확인|제출)$")).click()
    see(flow.get_by_text(BOILER_ERROR, exact=True).first, BOILER_ERROR, "setup boiler source error")
    settings_captures(page, shots, "05-flow-boiler-error-1440", "05-flow-boiler-error-390")
    keyboard_reach(page, hold)
    hold.press("Space")
    expect(hold).not_to_be_checked()
    settings_captures(page, shots, "05-flow-user", "05-flow-user-390")
    page.get_by_role("button", name=re.compile("^(확인|제출)$")).click()

    screen = "config flow device step"
    see_text(page, "이름 지정 및 할당", screen)
    see_field_value(page, "기기 이름", PARENT, screen)
    see_field_value(page, "기기 이름", THERMOSTAT, screen)
    finish = page.get_by_role("button", name="건너뛰고 완료")
    see(finish, "건너뛰고 완료", screen)
    shots.take(page, "06-flow-device")
    finish.click()

    page.goto(base + "/config/integrations/integration/kocom_wallpad")
    see_text(page, f"{len(DEVICES)}개 기기", "Kocom Wallpad integration page")
    see_text(page, f"{ENTITY_COUNT}개 엔티티", "Kocom Wallpad integration page")
    shots.take(page, "07-integration")

    page.goto(base + "/config/devices/dashboard")
    for name in DEVICES:
        see_text(page, name, "device list", exact=True)
    shots.take(page, "08-devices")

    page.get_by_text("엘리베이터", exact=True).filter(visible=True).first.click()
    page.wait_for_url(re.compile(r"/config/devices/device/"), timeout=WAIT_MS)
    for name in ("호출 0-0", "호출 상태 0-0", "방향 0-0", "층수 0-0"):
        see_text(page, name, "elevator device page", exact=True)
    row = page.locator("hui-sensor-entity-row").filter(has_text="방향 0-0").filter(has_text="도착")
    see(row, "방향 0-0: 도착", "elevator device page")
    shots.take(page, "08b-elevator-device")
    page.goto(base + "/config/devices/dashboard")

    screen = f"device page {THERMOSTAT}"
    page.get_by_text(THERMOSTAT, exact=True).filter(visible=True).first.click()
    page.wait_for_url(re.compile(r"/config/devices/device/"), timeout=WAIT_MS)
    see_text(page, THERMOSTAT, screen, exact=True)
    for name in THERMOSTAT_ENTITIES:
        see_text(page, name, screen, exact=True)
    see(page.get_by_text(CURRENT_TEMPERATURE), "현재 온도: 20 °C", screen)
    shots.take(page, "09-device")
    page.set_viewport_size(PHONE)
    see_text(page, THERMOSTAT, f"{screen} at 390 px", exact=True)
    shots.take(page, "10-device-390")
    page.set_viewport_size(DESKTOP)

    page.goto(base + "/config/entities?domain=kocom_wallpad")
    see_text(page, UNRELATED_ROW, "entity list", exact=True)
    for name in LISTED_ENTITIES:
        see_text(page, name, "entity list", exact=True)
    shots.take(page, "11-entities")
    search = page.get_by_placeholder(re.compile("엔티티 검색"))
    see(search, "엔티티 검색", "entity list")
    search.fill(SEARCH)
    see_text(page, "CO2 1-0", "entity search", exact=True)
    unseen(page.get_by_text(UNRELATED_ROW, exact=True), UNRELATED_ROW, "entity search")
    shots.take(page, "12-entity-search")


    page.goto(base + "/config/devices/dashboard")
    page.get_by_text("환기", exact=True).filter(visible=True).first.click()
    page.wait_for_url(re.compile(r"/config/devices/device/"), timeout=WAIT_MS)
    page.get_by_text("0-0", exact=True).filter(visible=True).first.click()
    fan = page.locator("ha-more-info-dialog")
    fan_dialog = page.get_by_role("dialog").filter(visible=True).last
    see(fan_dialog, "환기", "fan more-info")
    selector = fan.get_by_role("button", name=re.compile("모드"))
    see(selector, "모드", "fan preset selector")
    for viewport, name in ((DESKTOP, "13-fan-1440"), (PHONE, "14-fan-390")):
        page.set_viewport_size(viewport)
        selector.focus()
        selector.press("Enter")
        see_text(page, "자동", "fan preset options", exact=True)
        see_text(page, "환기", "fan preset options", exact=True)
        shots.take(page, name)
        page.keyboard.press("Escape")
        expect(selector).to_be_focused()
    page.keyboard.press("Escape")
    expect(fan_dialog).not_to_be_visible()

    page.set_viewport_size(DESKTOP)
    page.goto(base + "/config/devices/dashboard")
    page.get_by_text("일괄소등", exact=True).filter(visible=True).first.click()
    page.wait_for_url(re.compile(r"/config/devices/device/"), timeout=WAIT_MS)
    page.get_by_text("255-0", exact=True).filter(visible=True).first.click()
    cutoff = page.locator("ha-more-info-dialog")
    cutoff_dialog = page.get_by_role("dialog").filter(visible=True).last
    see(cutoff_dialog, "일괄소등", "cutoff more-info")
    for viewport, name in ((DESKTOP, "15-cutoff-1440"), (PHONE, "16-cutoff-390")):
        page.set_viewport_size(viewport)
        see_text(page, "일괄소등", "cutoff more-info")
        for role in ("switch", "slider", "combobox"):
            expect(cutoff.get_by_role(role)).to_have_count(0)
        expect(cutoff.get_by_role("button", name=re.compile("켜기|끄기|토글"))).to_have_count(0)
        shots.take(page, name)
    page.keyboard.press("Escape")
    expect(cutoff_dialog).not_to_be_visible()
    reconfigure_settings(page, base, shots, wallpad_port)


def run(base: str, out: Path, wallpad_port: int) -> None:
    """Onboard through the API, then drive the screens; raise on the first failed step."""
    shots = Shots(out)
    with sync_playwright() as p:
        api = p.request.new_context(base_url=base)
        try:
            onboard(api, base)
        finally:
            api.dispose()
        browser = p.chromium.launch()
        try:
            context = browser.new_context(
                viewport=DESKTOP,
                locale="ko-KR",
                timezone_id="Asia/Seoul",
            )
            page = context.new_page()
            try:
                steps(page, base, shots, wallpad_port)
            except BaseException:
                try:
                    page.screenshot(path=str(out / "failure.png"), full_page=True)
                except Exception:
                    pass
                raise
        finally:
            browser.close()
