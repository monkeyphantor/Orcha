//! Regression test for #5: the roster toggle disabled providers.
//!
//! The bundled dashboard (`python_version/orcha/ui/js/15_roster.js`, inlined into
//! `ORCHA_PAGE` by `build.rs`) used to bind recruit/dismiss clicks to every
//! `[data-prov]` element and to send the whole team as `{ active: next }`. Only the
//! provider switches may recruit or dismiss, and each click changes one provider.

use orcha_ui::ORCHA_PAGE;

#[test]
fn roster_click_handler_binds_only_provider_switches() {
    assert!(
        ORCHA_PAGE.contains(r#"querySelectorAll(".fx-switch[data-prov]")"#),
        "roster switches must be selected with .fx-switch[data-prov]"
    );
    assert!(
        !ORCHA_PAGE.contains(r#"querySelectorAll("[data-prov]")"#),
        "the bare [data-prov] selector also matches non-switch elements (#5)"
    );
}

#[test]
fn roster_toggle_sends_a_single_provider_change() {
    assert!(
        ORCHA_PAGE.contains("rosterSet({ provider: id"),
        "a roster switch must send {{ provider: id, on }}"
    );
    assert!(
        !ORCHA_PAGE.contains("rosterSet({ active: next }"),
        "sending the whole team as {{ active: next }} is the #5 bug"
    );
}
