"""Test-only systemd manager on a disposable message bus; never moves a process."""

import sys

from gi.repository import Gio, GLib

SYSTEMD = "org.freedesktop.systemd1"
MANAGER = SYSTEMD + ".Manager"
PATH = "/org/freedesktop/systemd1"
BROKER = "org.freedesktop.DBus"
BROKER_PATH = "/org/freedesktop/DBus"
JOB = PATH + "/job/17"


def serve(bus, case):
    subscribed = set()
    if case == "wrong sender":
        other = Gio.DBusConnection.new_for_address_sync(
            Gio.dbus_address_get_for_bus_sync(Gio.BusType.SESSION, None),
            Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION,
            None, None,
        )
    else:
        other = bus
    schema = Gio.DBusNodeInfo.new_for_xml(f"""
      <node><interface name="{MANAGER}">
        <method name="Subscribe"/>
        <method name="StartTransientUnit">
          <arg type="s" direction="in"/><arg type="s" direction="in"/>
          <arg type="a(sv)" direction="in"/><arg type="a(sa(sv))" direction="in"/>
          <arg type="o" direction="out"/>
        </method>
        <signal name="JobRemoved"><arg type="u"/><arg type="o"/>
          <arg type="s"/><arg type="s"/>
        </signal>
      </interface></node>""")

    def handle(connection, sender, path, interface, method, parameters, invocation):
        if method == "Subscribe":
            subscribed.add(sender)
            invocation.return_value(None)
            return
        unit, mode, properties, auxiliary = parameters.unpack()
        if sender not in subscribed or mode != "fail" or auxiliary or dict(properties) != {
            "PIDs": [0], "OOMPolicy": "continue", "MemoryAccounting": True,
            "MemoryMax": 67108864, "CollectMode": "inactive-or-failed",
        }:
            invocation.return_dbus_error(SYSTEMD + ".TestError", "Invalid scope request")
            return
        print("request", flush=True)
        if case == "rejected":
            invocation.return_dbus_error(SYSTEMD + ".UnitExists", "The scope already exists")
            return
        if case == "no reply":
            return
        if case == "manager left":
            connection.close_sync(None)
            return
        signal = (18, PATH + "/job/18", unit, "done") if case == "other job" else (
            17, JOB, "other.scope" if case == "other unit" else unit, "failed" if case == "failed" else "done"
        )
        reply = GLib.Variant("(o)", (JOB,))
        if case == "late signal":
            invocation.return_value(reply)
        # Usually deliver the signal before replying to the method call.
        # Direct delivery from the other peer bypasses the broadcast match.
        other.emit_signal(sender if case == "wrong sender" else None,
                          PATH, MANAGER, "JobRemoved", GLib.Variant("(uoss)", signal))
        other.flush_sync(None)
        if case != "late signal":
            invocation.return_value(reply)

    bus.register_object(PATH, schema.interfaces[0], handle, None, None)
    call = bus.call_sync
    call(BROKER, BROKER_PATH, BROKER, "RequestName", GLib.Variant("(su)", (SYSTEMD, 0)),
         None, Gio.DBusCallFlags.NONE, 2000, None)
    bus_id, = call(BROKER, BROKER_PATH, BROKER, "GetId", None, None,
                   Gio.DBusCallFlags.NONE, 2000, None).unpack()
    print(bus_id, bus.get_unique_name(), flush=True)
    GLib.MainLoop().run()


if __name__ == "__main__":
    serve(Gio.bus_get_sync(Gio.BusType.SESSION, None), sys.argv[1])
