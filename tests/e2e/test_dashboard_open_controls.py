"""Background refreshes must not interrupt a control the user is using.

Every page is rebuilt from scratch on each repaint, and five pages repaint on a
5s timer (Logs on a 10s one). Removing an open <select> from the document closes
its popup, so any list longer than five seconds' reading shut in the user's
face, over and over. `render()` / `renderInBackground()` in dashboard.js now
hold a repaint back while a control is in use and run it on release.

The timers here are the dashboard's own, only faster: an init script shortens
the two poll intervals, so what is exercised is the real poll -> load -> repaint
path and not a hand-called `render()`.

Runs on any engine: `pytest tests/e2e/test_dashboard_open_controls.py
-m browser --browser firefox`.
"""

from __future__ import annotations

import json

import pytest
from netllm_core.models import ModelPool

from .conftest import DASHBOARD_READY, DASHBOARD_READY_TIMEOUT_MS

FAST_POLL_MS = 250

# Poll intervals are told apart from every other timer by their exact period.
# `__polls` counts passes that finished loading, whether or not they repainted.
FAST_POLLS = f"""
(() => {{
  const real = window.setInterval.bind(window);
  window.__polls = 0;
  window.__pollsPaused = false;
  window.__pollBusy = false;
  window.setInterval = (fn, ms, ...rest) => {{
    if (ms !== 5000 && ms !== 10000) return real(fn, ms, ...rest);
    return real(async () => {{
      if (window.__pollBusy || window.__pollsPaused) return;
      window.__pollBusy = true;
      try {{
        await fn();
        window.__polls += 1;
      }} finally {{
        window.__pollBusy = false;
      }}
    }}, {FAST_POLL_MS});
  }};
}})()
"""

NO_OPEN_PSEUDO_CLASS = """
(() => {
  const real = CSS.supports.bind(CSS);
  CSS.supports = (...args) =>
    String(args[0]).includes(":open") ? false : real(...args);
})()
"""

REGION = 'select[id="cloud-region-moonshot"]'

# (page, script that reaches the sub-view, selector of one <select> in it).
# Every <select> on a page that repaints on a timer.
POLLED_SELECTS = [
    ("models", "modelsViewMode = 'nodes'", 'select[aria-label^="Add gemma4"]'),
    ("models", "modelsViewMode = 'aliases'", 'select[aria-label^="Alias"]'),
    ("models", "state.openPoolId = 'chat'", 'select[aria-label^="Add a host"]'),
    ("models", "state.openPoolId = 'chat'", 'select[aria-label^="Add a model"]'),
    ("backends", "", 'select[id^="sf-provider-"]'),
    ("backends", "", 'select[id^="sf-api_format-"]'),
    ("cloud", "", REGION),
    ("cloud", "", 'select[id="cloud-format-moonshot"]'),
    ("cloud", "", 'select[id^="sf-fallback-"]'),
]


@pytest.fixture
def agent_config(agent_config):  # noqa: ANN001, ANN201 - extends conftest's
    cfg, path = agent_config
    cfg.routing.model_pools = {"chat": ModelPool(hosts=["e2e-host"], models=["bge-m3"])}
    return cfg, path


@pytest.fixture
def live(page, agent):  # noqa: ANN001, ANN201
    """The dashboard with its own pollers running fast."""
    errors: list[str] = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.add_init_script(FAST_POLLS)
    page.goto(f"{agent.base_url}/ui/", wait_until="load")
    page.wait_for_function(DASHBOARD_READY, timeout=DASHBOARD_READY_TIMEOUT_MS)
    yield page
    assert errors == []


def _show(page, key: str, script: str = "") -> None:  # noqa: ANN001
    page.evaluate(
        """([key, script]) => {
          navigate(key);
          if (script) (0, eval)(script);
          document.querySelectorAll('.page.active details').forEach((d) => {
            d.open = true;
          });
          render();
        }""",
        [key, script],
    )
    # collapsiblePanel persists a toggle asynchronously; only then does it
    # survive the repaints these tests are about.
    page.wait_for_timeout(50)
    page.evaluate(
        "() => document.querySelectorAll('.page.active details')"
        ".forEach((d) => { d.open = true; })"
    )
    page.wait_for_timeout(50)


def _wait_polls(page, count: int = 3) -> None:  # noqa: ANN001
    """Wait for `count` whole polls to finish loading from now."""
    start = page.evaluate("() => window.__polls")
    page.wait_for_function(
        "(n) => window.__polls >= n", arg=start + count, timeout=30_000
    )


def _open(page, selector: str) -> None:  # noqa: ANN001
    """Open a <select> the way a user would, and remember the node.

    Polls stand still for the moment it takes: at this rate they can repaint
    between finding the control and clicking it, which no 5s timer does.
    """
    page.evaluate("() => { window.__pollsPaused = true; }")
    page.wait_for_function("() => !window.__pollBusy")
    select = page.locator(selector).first
    select.scroll_into_view_if_needed()
    if page.context.browser.browser_type.name == "firefox":
        # Playwright's synthetic mouseup lands on Firefox's popup and dismisses
        # it, which a real click does not do. Space opens it without a mouse.
        select.focus()
        page.keyboard.press("Space")
    else:
        select.click()
    page.evaluate(
        "(s) => { window.__node = document.querySelector('.page.active ' + s)"
        " || document.querySelector(s); window.__pollsPaused = false; }",
        selector,
    )


def _dismiss(page) -> None:  # noqa: ANN001
    """Close the dropdown without choosing anything."""
    page.keyboard.press("Escape")
    # Firefox draws the popup in another process, which Playwright's keys never
    # reach; losing focus closes it there.
    page.evaluate("() => window.__node.blur()")


def _choose_next(page) -> None:  # noqa: ANN001
    """Move one option down and take it."""
    if page.context.browser.browser_type.name == "firefox":
        pytest.skip("Playwright cannot type into Firefox's out-of-process popup")
    page.keyboard.press("ArrowDown")
    page.keyboard.press("Enter")


def _is_open(page) -> bool:  # noqa: ANN001
    return page.evaluate(
        "() => window.__node.isConnected && window.__node.matches(':open')"
    )


def _attached(page) -> bool:  # noqa: ANN001
    return page.evaluate("() => window.__node.isConnected")


def _wait_repaint(page) -> None:  # noqa: ANN001
    """The node in use has been replaced, i.e. the held repaint ran."""
    page.wait_for_function("() => !window.__node.isConnected", timeout=5_000)


# --- dropdowns ------------------------------------------------------------


@pytest.mark.parametrize(
    ("key", "script", "selector"),
    POLLED_SELECTS,
    ids=[f"{k}-{s.split('[', 1)[1][:24]}" for k, _, s in POLLED_SELECTS],
)
def test_open_dropdown_survives_polling(  # noqa: ANN201
    live,  # noqa: ANN001
    key: str,
    script: str,
    selector: str,
):
    _show(live, key, script)
    _open(live, selector)
    assert _is_open(live), "the test could not open the dropdown"

    _wait_polls(live, 3)

    assert _attached(live), "a poll rebuilt the page under an open dropdown"
    assert _is_open(live)

    _dismiss(live)
    _wait_repaint(live)


def test_highlight_survives_and_the_choice_is_accepted(live) -> None:  # noqa: ANN001
    """Moving down the list spans several polls; the choice must still land."""
    _show(live, "cloud")
    _open(live, REGION)
    if live.context.browser.browser_type.name == "firefox":
        pytest.skip("Playwright cannot type into Firefox's out-of-process popup")
    live.keyboard.press("ArrowDown")
    _wait_polls(live, 2)
    live.keyboard.press("ArrowDown")
    _wait_polls(live, 2)
    live.keyboard.press("Enter")

    live.wait_for_function("() => state.dirty", timeout=5_000)
    chosen = live.evaluate(
        "() => ({ value: window.__node.value, third: window.__node.options[2].value,"
        " draft: state.configDraft.cloud.providers.moonshot.region })"
    )
    assert chosen["draft"] == chosen["value"] == chosen["third"]
    _wait_polls(live, 2)
    assert (
        live.evaluate(f"() => document.querySelector('{REGION}').value")
        == (chosen["third"])
    )


def test_a_control_no_page_has_yet_is_covered(live) -> None:  # noqa: ANN001
    """The guard is central: a page added tomorrow needs no code of its own."""
    live.evaluate(
        """() => registerPage('overview', (root) => {
          const select = el('select');
          select.id = 'tomorrow';
          for (let i = 0; i < 60; i += 1) select.add(new Option(`model-${i}`));
          root.appendChild(select);
        })"""
    )
    _show(live, "overview")
    _open(live, "#tomorrow")
    _wait_polls(live, 3)
    assert _attached(live) and _is_open(live)


def test_data_keeps_arriving_and_is_shown_on_close(live) -> None:  # noqa: ANN001
    """Held, not dropped: the header moves at once, the page on release."""
    _show(live, "cloud")
    _open(live, REGION)

    def renamed(route) -> None:  # noqa: ANN001
        body = route.fetch().json()
        body["hostname"] = "renamed-host"
        body["uptime_s"] = 987654
        route.fulfill(body=json.dumps(body), content_type="application/json")

    live.route("**/netllm/v1/status*", renamed)
    live.wait_for_function(
        "() => document.getElementById('agent-status-line')"
        ".textContent.includes('renamed-host')",
        timeout=10_000,
    )
    assert _attached(live)
    shown = "() => document.querySelector('#page-cloud').textContent"
    expected = live.evaluate("() => formatDuration(987654)")
    assert expected not in live.evaluate(shown)

    _dismiss(live)
    _wait_repaint(live)
    assert expected in live.evaluate(shown)
    live.unroute_all(behavior="ignoreErrors")


def test_choice_lands_when_the_config_changed_meanwhile(live) -> None:  # noqa: ANN001
    """Controls write to the draft they were rendered from.

    Swapping the draft under a held page would make the choice vanish: accepted
    on screen, written to an object nobody reads any more.
    """
    _show(live, "cloud")
    _open(live, REGION)

    def edited_elsewhere(route) -> None:  # noqa: ANN001
        body = route.fetch().json()
        body["routing"]["max_backend_failures"] = 77
        route.fulfill(body=json.dumps(body), content_type="application/json")

    live.route("**/netllm/v1/config", edited_elsewhere)
    _wait_polls(live, 3)
    _choose_next(live)
    live.wait_for_function("() => state.dirty", timeout=5_000)
    assert live.evaluate(
        "() => window.__node.value !== ''"
        " && state.configDraft.cloud.providers.moonshot.region === window.__node.value"
    )
    # The other change is reported, not silently overwritten or applied.
    _wait_repaint(live)
    assert live.evaluate("() => state.configDrift") is True
    live.unroute_all(behavior="ignoreErrors")


def test_config_changed_elsewhere_still_arrives_when_idle(live) -> None:  # noqa: ANN001
    _show(live, "cloud")

    def edited_elsewhere(route) -> None:  # noqa: ANN001
        body = route.fetch().json()
        body["routing"]["max_backend_failures"] = 77
        route.fulfill(body=json.dumps(body), content_type="application/json")

    live.route("**/netllm/v1/config", edited_elsewhere)
    live.wait_for_function(
        "() => state.configDraft.routing.max_backend_failures === 77", timeout=10_000
    )
    live.unroute_all(behavior="ignoreErrors")


def test_a_finished_action_does_not_close_a_dropdown(live) -> None:  # noqa: ANN001
    """Not only timers: a scan or key check can finish while a list is open."""
    _show(live, "routing")
    _open(live, 'select[id^="sf-default_strategy-"]')
    live.evaluate("() => render()")
    assert _attached(live) and _is_open(live)
    _dismiss(live)
    _wait_repaint(live)


def test_coming_back_to_the_tab_does_not_close_a_dropdown(live) -> None:  # noqa: ANN001
    """Pages without a poller still refresh when the tab becomes visible."""
    _show(live, "routing")
    _open(live, 'select[id^="sf-default_strategy-"]')
    with live.expect_response("**/netllm/v1/harnesses"):
        live.evaluate("() => document.dispatchEvent(new Event('visibilitychange'))")
    live.wait_for_timeout(500)
    assert _attached(live) and _is_open(live)


# --- the hold always ends ---------------------------------------------------


def test_a_dropdown_left_open_cannot_freeze_the_page(live) -> None:  # noqa: ANN001
    _show(live, "cloud")
    _open(live, REGION)
    _wait_polls(live, 2)
    assert _attached(live)
    live.evaluate(
        "() => { const now = performance.now.bind(performance);"
        " performance.now = () => now() + 6 * 60 * 1000; }"
    )
    _wait_repaint(live)


def test_leaving_the_page_is_never_held_back(live) -> None:  # noqa: ANN001
    _show(live, "cloud")
    _open(live, REGION)
    _wait_polls(live, 1)
    live.evaluate("() => navigate('overview')")
    assert live.evaluate(
        "() => document.querySelector('#page-overview h1') !== null"
        " && !document.querySelector('#page-overview').textContent"
        ".includes('Still contacting')"
    )
    live.evaluate(
        "() => { window.__node = document.querySelector('#page-overview h1'); }"
    )
    _wait_repaint(live)


@pytest.fixture
def live_without_open(page, agent):  # noqa: ANN001, ANN201
    """A browser older than `:open` (Chrome 133, Firefox 136, Safari 26)."""
    page.add_init_script(NO_OPEN_PSEUDO_CLASS)
    page.add_init_script(FAST_POLLS)
    page.goto(f"{agent.base_url}/ui/", wait_until="load")
    page.wait_for_function(DASHBOARD_READY, timeout=DASHBOARD_READY_TIMEOUT_MS)
    assert page.evaluate("() => OPEN_PICKER_SELECTOR") == ""
    return page


def test_older_browsers_hold_by_gesture(live_without_open) -> None:  # noqa: ANN001
    page = live_without_open
    _show(page, "cloud")
    _open(page, REGION)
    _wait_polls(page, 3)
    assert _attached(page)
    _choose_next(page)
    page.wait_for_function("() => state.dirty", timeout=5_000)
    _wait_repaint(page)


def test_older_browsers_release_on_dismissal_or_deadline(
    live_without_open,  # noqa: ANN001
) -> None:
    page = live_without_open
    _show(page, "cloud")
    _open(page, REGION)
    _wait_polls(page, 2)
    assert _attached(page)
    page.evaluate(
        "() => window.__node.dispatchEvent("
        "new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))"
    )
    _wait_repaint(page)

    # Dismissed with no event at all: macOS swallows the click that does it.
    _dismiss(page)
    _open(page, REGION)
    _wait_polls(page, 2)
    assert _attached(page)
    page.evaluate(
        "() => { const now = performance.now.bind(performance);"
        " performance.now = () => now() + 61 * 1000; }"
    )
    _wait_repaint(page)


# --- focus, text, sections, scroll ------------------------------------------


def test_focus_and_caret_survive_polling(live) -> None:  # noqa: ANN001
    _show(live, "models")
    live.click("#models-search")
    live.keyboard.type("gemma")
    live.keyboard.press("ArrowLeft")
    live.keyboard.press("ArrowLeft")
    live.evaluate("() => { window.__node = document.getElementById('models-search'); }")
    _wait_repaint(live)

    state = live.evaluate(
        "() => [document.activeElement.id, document.activeElement.selectionStart]"
    )
    assert state == ["models-search", 3]
    live.keyboard.type("X")
    assert live.input_value("#models-search") == "gemXma"


def test_half_typed_secret_survives_polling(live) -> None:  # noqa: ANN001
    """This field is never filled from the draft, so a repaint blanked it."""
    _show(live, "backends")
    field = '.page.active input[type="password"]'
    live.click(field)
    live.keyboard.type("half-typed")
    live.evaluate(
        "(s) => { window.__node = document.querySelector(s); }",
        field,
    )
    _wait_repaint(live)
    assert live.input_value(field) == "half-typed"
    assert live.evaluate("() => document.activeElement.type") == "password"
    assert live.evaluate("() => state.dirty") is True


def test_discarding_edits_does_not_bring_text_back(live) -> None:  # noqa: ANN001
    _show(live, "backends")
    field = '.page.active input[type="password"]'
    live.click(field)
    live.keyboard.type("half-typed")
    live.once("dialog", lambda dialog: dialog.accept())
    with live.expect_response("**/netllm/v1/harnesses"):
        live.click("#btn-refresh")
    live.wait_for_function(
        "(s) => document.querySelector(s)?.value === ''", arg=field, timeout=10_000
    )
    _wait_polls(live, 2)
    assert live.input_value(field) == ""


def test_focus_never_moves_to_another_row(live) -> None:  # noqa: ANN001
    """Better no focus than the next keystroke landing in someone else's URL."""
    live.evaluate(
        """() => {
          window.__rows = ['http://a', 'http://b', 'http://c'];
          registerPage('overview', (root) => {
            window.__rows.forEach((url) => {
              const input = el('input');
              input.type = 'text';
              input.value = url;
              input.setAttribute('aria-label', 'Pinned peer URL');
              root.appendChild(input);
            });
          });
        }"""
    )
    _show(live, "overview")
    live.evaluate(
        "() => { window.__node = document.querySelectorAll('#page-overview input')[1];"
        " window.__node.focus();"
        " window.__rows = ['http://b', 'http://a', 'http://c']; }"
    )
    _wait_repaint(live)
    assert live.evaluate("() => document.activeElement.value") == "http://b"

    live.evaluate(
        "() => { window.__node = document.activeElement;"
        " window.__rows = ['http://a', 'http://c']; }"
    )
    _wait_repaint(live)
    assert live.evaluate("() => document.activeElement === document.body")


def test_draft_sections_and_scroll_survive_polling(live) -> None:  # noqa: ANN001
    _show(live, "cloud")
    live.evaluate(
        """() => {
          state.configDraft.cloud.providers.moonshot.base_url = 'http://draft.example';
          markDirty();
          render();
          document.getElementById('page-main').scrollTop = 300;
          window.__node = document.querySelector('#page-cloud h1');
        }"""
    )
    before = live.evaluate(
        "() => ({ top: document.getElementById('page-main').scrollTop,"
        " open: document.querySelectorAll('#page-cloud details[open]').length })"
    )
    assert before["top"] == 300 and before["open"] > 1
    _wait_repaint(live)
    _wait_polls(live, 2)
    after = live.evaluate(
        "() => ({ top: document.getElementById('page-main').scrollTop,"
        " open: document.querySelectorAll('#page-cloud details[open]').length })"
    )
    assert after == before
    assert live.input_value("#cloud-baseurl-moonshot") == "http://draft.example"


def test_an_open_sheet_keeps_editing_the_live_draft(live) -> None:  # noqa: ANN001
    """A sheet holds draft objects open for as long as the user needs."""
    live.evaluate("() => navigate('cloud')")
    live.evaluate(
        """() => {
          window.__entry = state.configDraft.cloud.providers;
          window.__sheet = openSheet('Editor', (sheet) => {
            sheet.appendChild(button('Done', '', () => {}));
          });
          window.__node = document.querySelector('#page-cloud h1');
        }"""
    )

    def edited_elsewhere(route) -> None:  # noqa: ANN001
        body = route.fetch().json()
        body["routing"]["max_backend_failures"] = 77
        route.fulfill(body=json.dumps(body), content_type="application/json")

    live.route("**/netllm/v1/config", edited_elsewhere)
    _wait_polls(live, 3)
    assert _attached(live)
    assert live.evaluate(
        "() => state.configDraft.cloud.providers === window.__entry"
    ), "the draft was replaced underneath an open sheet"
    live.evaluate("() => window.__sheet.close()")
    _wait_repaint(live)
    assert live.evaluate("() => state.configDraft.routing.max_backend_failures") == 77
    live.unroute_all(behavior="ignoreErrors")
