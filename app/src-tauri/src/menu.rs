//! The macOS web view adds browser entries to its right-click menu (Reload, Inspect Element…).
//!
//! The interface already refuses that menu outside text fields, but WebKit does not tell it about
//! clicks inside the sandboxed book preview, so the entries are taken out here as well.

use objc2::ffi::class_addMethod;
use objc2::runtime::{AnyClass, AnyObject, Imp, Sel};
use objc2::{msg_send, sel};
use objc2_app_kit::{NSEvent, NSMenu, NSUserInterfaceItemIdentification};

const BROWSER: [&str; 5] = [
    "WKMenuItemIdentifierReload",
    "WKMenuItemIdentifierInspectElement",
    "WKMenuItemIdentifierGoBack",
    "WKMenuItemIdentifierGoForward",
    "WKMenuItemIdentifierOpenFrameInNewWindow",
];

unsafe extern "C-unwind" fn will_open(_view: &AnyObject, _cmd: Sel, menu: &NSMenu, _event: &NSEvent) {
    for item in menu.itemArray() {
        if item.identifier().is_some_and(|id| BROWSER.contains(&id.to_string().as_str())) {
            menu.removeItem(&item);
        }
    }
    if menu.itemArray().iter().all(|item| item.isSeparatorItem()) {
        menu.removeAllItems(); // an empty menu is not shown
    }
    while let Some(last) = menu.itemArray().lastObject().filter(|item| item.isSeparatorItem()) {
        menu.removeItem(&last);
    }
}

/// # Safety
/// `view` must be a live WKWebView, and this must run on the main thread.
pub unsafe fn without_browser_entries(view: *mut std::ffi::c_void) {
    unsafe {
        let class: *mut AnyClass = msg_send![view.cast::<AnyObject>(), class];
        let method: unsafe extern "C-unwind" fn(&AnyObject, Sel, &NSMenu, &NSEvent) = will_open;
        // Adds nothing if the web view ever brings its own version.
        class_addMethod(class, sel!(willOpenMenu:withEvent:), std::mem::transmute::<_, Imp>(method), c"v@:@@".as_ptr());
    }
}
