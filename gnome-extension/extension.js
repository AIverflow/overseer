/* Overseer Focus: raise a window by pid, from inside the Shell.
 *
 * On Wayland an application cannot raise another application's window. Overseer asks this extension
 * over the session bus; the extension walks the Shell's window list and activates the match.
 *
 * D-Bus (path /org/overseer/Focus):
 *   org.overseer.Focus1.ActivateByPid(u pid, s hint, i ordinal) -> (b ok, i index, i count)
 *   org.overseer.Focus1.ListWindows(u pid)                      -> (i count, as titles)
 *   org.overseer.Focus1.Version()                               -> (u api)
 *
 * Only processes of the same user can reach the session bus, and they can raise their own windows
 * anyway: the bus name grants nothing a session client could not already do.
 *
 * The bus name is owned twice: `io.github.aiverflow.OverseerFocus` (reverse-DNS, the one to use) and
 * the original `org.overseer.Focus`, so a board installed before the rename keeps working.
 */
import Gio from 'gi://Gio';

import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';

const API = 2;  // bump when a method or an output changes: the board reads it to pick its arguments
const BUS_NAMES = ['io.github.aiverflow.OverseerFocus', 'org.overseer.Focus'];
const OBJECT_PATH = '/org/overseer/Focus';
const IFACE = `
<node>
  <interface name="org.overseer.Focus1">
    <method name="ActivateByPid">
      <arg type="u" direction="in" name="pid"/>
      <arg type="s" direction="in" name="hint"/>
      <arg type="i" direction="in" name="ordinal"/>
      <arg type="b" direction="out" name="ok"/>
      <arg type="i" direction="out" name="index"/>
      <arg type="i" direction="out" name="count"/>
    </method>
    <method name="ListWindows">
      <arg type="u" direction="in" name="pid"/>
      <arg type="i" direction="out" name="count"/>
      <arg type="as" direction="out" name="titles"/>
    </method>
    <method name="Version">
      <arg type="u" direction="out" name="api"/>
    </method>
  </interface>
</node>`;

const last_raised = new Map();  // pid -> the window this extension raised for it last

function all_windows() {
    // Meta.Display.list_all_windows() is the supported way to walk the window list.
    // Shell.Global.get_window_actors() is the older one: kept as a fallback, removed in some Shells.
    if (global.display && global.display.list_all_windows)
        return global.display.list_all_windows();
    return global.get_window_actors().map(actor => actor.meta_window);
}

function windows_of(pid) {
    // Several windows can share one pid: every GNOME Terminal window belongs to the same server
    // process, and a single-instance kitty opens all of its OS windows in one process. The windows
    // are sorted by creation order, which is the order kitty numbers its OS windows in and the order
    // `ordinal` names them in.
    return all_windows()
        .filter(win => win && !win.is_skip_taskbar() && win.get_pid() === pid)
        .sort((a, b) => a.get_stable_sequence() - b.get_stable_sequence());
}

function most_wanted(pid, matches, hint, ordinal) {
    if (!matches.length)
        return null;

    // A title hint picks the window when exactly one of them carries it: kitty titles an OS window
    // after the tab it holds, and the tab was just selected. Two windows can share that title, hence
    // "exactly one" — otherwise fall through.
    if (hint) {
        const norm = s => (s || '').toLowerCase();
        const exact = matches.filter(w => norm(w.get_title()) === norm(hint));
        const loose = matches.filter(w => norm(w.get_title()).includes(norm(hint)));
        if (exact.length === 1)
            return exact[0];
        if (loose.length === 1)
            return loose[0];
    }

    // The caller may know the window by creation order (kitty numbers its OS windows that way and the
    // list above is sorted the same).
    if (ordinal >= 0 && ordinal < matches.length)
        return matches[ordinal];

    // Nothing names the window. Re-raising the one already in front would do nothing at all — that is
    // what made a click on a session in another window look broken — so move to the next window, and
    // the click after that to the one after it. With a single window this is that window.
    const focused = global.display.focus_window;
    const at = matches.indexOf(focused);
    if (at >= 0)
        return matches[(at + 1) % matches.length];

    // None of them in front: the one raised last, else the most recently used.
    const last = last_raised.get(pid);
    return matches.find(w => w === last) || matches[matches.length - 1];
}

export default class OverseerFocusExtension extends Extension {
    enable() {
        this._dbus = Gio.DBusExportedObject.wrapJSObject(IFACE, {
            ActivateByPid(pid, hint, ordinal) {
                const matches = windows_of(pid);
                const win = most_wanted(pid, matches, hint, ordinal);
                if (!win)
                    return [false, -1, 0];
                last_raised.set(pid, win);
                // Meta.Window.activate() unminimizes the window (and its transient parents) itself
                Main.activateWindow(win, global.get_current_time());
                return [true, matches.indexOf(win), matches.length];
            },

            ListWindows(pid) {
                const matches = windows_of(pid);
                return [matches.length, matches.map(w => w.get_title() || '')];
            },

            Version() {
                return [API];
            },
        });
        this._dbus.export(Gio.DBus.session, OBJECT_PATH);
        this._names = BUS_NAMES.map(name => Gio.bus_own_name_on_connection(Gio.DBus.session, name,
            Gio.BusNameOwnerFlags.NONE, null, null));
    }

    disable() {
        // Stop answering before the object goes away: a client must not find a name with no method.
        for (const id of this._names || [])
            Gio.bus_unown_name(id);
        this._names = null;
        this._dbus?.unexport();
        this._dbus = null;
        last_raised.clear();
    }
}
