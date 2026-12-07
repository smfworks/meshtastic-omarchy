import QtQuick
import Quickshell
import Quickshell.Io
import qs.Commons
import qs.Commons as Commons
import qs.Ui

// Popup for the Meshtastic bar widget. Reads `mtx widget` (one JSON line from
// the local daemon); never talks to the radio itself.
Panel {
  id: root
  moduleName: "smfworks.meshtastic"
  ipcTarget: "smfworks.meshtastic"
  manageIpc: false

  property var anchorItem: null
  property var hostWidget: null
  readonly property var barIdentity: hostWidget || root

  readonly property string mtx: Quickshell.env("HOME") + "/.local/bin/mtx"
  property var st: ({ running: false, connected: false })

  // nf-md-radio_tower (U+F0440)
  readonly property string label: "\uDB81\uDC40"
  readonly property string badge: !st.running ? "off" : (!st.connected ? "!" : (st.recent > 0 ? String(st.recent) : ""))
  readonly property color fg: bar ? bar.foreground : Commons.Color.foreground
  readonly property color dim: Qt.darker(fg, 1.55)
  readonly property color urgent: bar ? bar.urgent : Commons.Color.urgent
  readonly property string fontFamily: bar ? bar.fontFamily : Style.font.family

  function refresh() { if (!poll.running) poll.running = true }
  function open() { root.controller.show(); refresh() }
  function openFromHotkey() { root.controller.show(); refresh() }
  function close() { root.controller.hide() }
  function toggle() { if (root.opened) root.close(); else root.openFromHotkey() }
  function switchPanel(direction) {
    if (root.bar && typeof root.bar.switchPanelFrom === "function")
      return root.bar.switchPanelFrom(root.barIdentity, direction)
    return false
  }
  function launchApp() {
    Quickshell.execDetached([root.mtx, "open"])
    root.close()
  }
  function killBot() {
    Quickshell.execDetached([root.mtx, "bot", "kill"])
    Qt.callLater(root.refresh)
  }

  function statusLine() {
    if (!st.running) return "Daemon not running"
    if (!st.connected) return "Radio disconnected"
    return "Connected"
  }
  function batteryLine() {
    if (st.battery_level === undefined || st.battery_level === null) return "—"
    return st.battery_level > 100 ? "powered" : st.battery_level + "%"
  }

  Process {
    id: poll
    command: [root.mtx, "widget"]
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: {
        try {
          root.st = JSON.parse(String(text || "").trim())
        } catch (e) {
          root.st = { running: false, connected: false }
        }
      }
    }
    onExited: function(code) { if (code !== 0) root.st = { running: false, connected: false } }
  }

  Timer {
    interval: root.opened ? 5000 : 20000
    running: true
    repeat: true
    triggeredOnStart: true
    onTriggered: root.refresh()
  }

  ShellIpc {
    target: root.ipcTarget
    function open(): void { root.openFromHotkey() }
    function close(): void { root.close() }
    function show(): void { root.openFromHotkey() }
    function hide(): void { root.close() }
    function toggle(): void { root.toggle() }
    function app(): void { root.launchApp() }
  }

  KeyboardPanel {
    id: panel
    anchorItem: root.anchorItem
    owner: root.barIdentity
    bar: root.bar
    open: root.opened
    centerOnBar: false
    focusTarget: panel.loadedContent
    contentWidth: panel.fittedContentWidth(Style.space(340))
    contentHeight: panel.fittedContentHeight(panel.loadedContentHeight)

    content: PanelKeyCatcher {
      anchors.fill: parent
      implicitHeight: column.implicitHeight
      onReturnRequested: root.launchApp()
      onCloseRequested: root.close()
      onTabRequested: function(direction) { root.switchPanel(direction) }

      Column {
        id: column
        width: parent.width
        spacing: Style.space(10)
        topPadding: Style.space(14)
        bottomPadding: Style.space(14)

        Row {
          x: Style.space(16)
          spacing: Style.space(12)
          Text {
            textFormat: Text.PlainText
            text: root.label
            color: root.st.connected ? root.fg : root.urgent
            font.family: root.fontFamily
            font.pixelSize: Style.font.display
          }
          Column {
            anchors.verticalCenter: parent.verticalCenter
            Text {
              textFormat: Text.PlainText
              text: root.st.name || "Meshtastic"
              color: root.fg
              font.family: root.fontFamily
              font.pixelSize: Style.font.body
              font.bold: true
            }
            Text {
              textFormat: Text.PlainText
              text: root.statusLine()
              color: root.st.connected ? root.dim : root.urgent
              font.family: root.fontFamily
              font.pixelSize: Style.font.caption
            }
          }
        }

        PanelSeparator { width: parent.width }

        Grid {
          x: Style.space(16)
          columns: 2
          columnSpacing: Style.space(18)
          rowSpacing: Style.space(4)
          visible: root.st.running === true
          Repeater {
            model: [
              "Node", String(root.st.id || "—"),
              "Nodes heard", String(root.st.nodes ?? "—"),
              "Messages (1 h)", String(root.st.recent ?? 0),
              "Battery", root.batteryLine(),
              "Channel use", (root.st.channel_utilization !== undefined && root.st.channel_utilization !== null) ? Number(root.st.channel_utilization).toFixed(1) + "%" : "—",
              "Airtime (1 h)", Number(root.st.duty_pct ?? 0).toFixed(2) + "%",
              "AI bot", root.st.bot || "off"
            ]
            delegate: Text {
              required property var modelData
              required property int index
              textFormat: Text.PlainText
              text: String(modelData)
              color: index % 2 === 0 ? root.dim : root.fg
              font.family: root.fontFamily
              font.pixelSize: Style.font.body
            }
          }
        }

        PanelSeparator { width: parent.width }

        Row {
          x: Style.space(16)
          spacing: Style.space(10)
          PanelActionButton {
            iconText: "\uf2d0"
            tooltipText: "Open Meshtastic (Enter)"
            foreground: root.fg
            fontFamily: root.fontFamily
            onClicked: root.launchApp()
          }
          Text {
            textFormat: Text.PlainText
            anchors.verticalCenter: parent.verticalCenter
            text: "Open app"
            color: root.fg
            font.family: root.fontFamily
            font.pixelSize: Style.font.body
          }
          Item { width: Style.space(16); height: 1 }
          PanelActionButton {
            visible: root.st.bot === "on"
            iconText: "\uf28d"
            tooltipText: "Kill the AI bot now"
            foreground: root.fg
            hoverColor: root.urgent
            fontFamily: root.fontFamily
            onClicked: root.killBot()
          }
          Text {
            visible: root.st.bot === "on"
            textFormat: Text.PlainText
            anchors.verticalCenter: parent.verticalCenter
            text: "Stop AI bot"
            color: root.urgent
            font.family: root.fontFamily
            font.pixelSize: Style.font.body
          }
        }
      }
    }
  }
}
