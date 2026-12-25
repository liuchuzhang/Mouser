pragma ComponentBehavior: Bound

import QtQuick
import QtQuick.Controls
import QtQuick.Controls.Material
import QtQuick.Layouts
import "Theme.js" as Theme

Rectangle {
    id: card
    readonly property var theme: Theme.palette(uiState.darkMode)
    readonly property var s: lm.strings
    readonly property var settings: backend.smoothScroll
    implicitHeight: content.implicitHeight + 40
    radius: Theme.radius
    color: theme.bgCard
    border.color: theme.border

    component LabelText: Text {
        font.family: uiState.fontFamily
        font.pixelSize: 13
        color: card.theme.textPrimary
    }

    component ActionButton: Button {
        flat: true
        font.family: uiState.fontFamily
        font.pixelSize: 12
        font.capitalization: Font.MixedCase
        Material.foreground: card.theme.accent
        focusPolicy: Qt.StrongFocus
    }

    Column {
        id: content
        anchors { left: parent.left; right: parent.right; top: parent.top; margins: 20 }
        spacing: 10

        RowLayout {
            width: parent.width
            spacing: 12
            Column {
                Layout.fillWidth: true
                spacing: 4
                Row {
                    spacing: 10
                    LabelText {
                        text: card.s["scroll.smooth"]
                        font.pixelSize: 16
                        font.bold: true
                    }
                    Rectangle {
                        width: scopeLabel.implicitWidth + 16
                        height: scopeLabel.implicitHeight + 6
                        radius: 6
                        color: card.theme.accentDim
                        anchors.verticalCenter: parent.verticalCenter
                        LabelText {
                            id: scopeLabel
                            anchors.centerIn: parent
                            text: card.s["scroll.smooth_global"]
                            font.pixelSize: 11
                            color: card.theme.accent
                        }
                    }
                }
                LabelText {
                    width: parent.width
                    text: card.s["scroll.smooth_hint"]
                    font.pixelSize: 12
                    color: card.theme.textSecondary
                    wrapMode: Text.WordWrap
                }
            }
            Switch {
                checked: card.settings.enabled
                Accessible.name: card.s["scroll.smooth"]
                Material.accent: card.theme.accent
                focusPolicy: Qt.StrongFocus
                onClicked: backend.setSmoothScrollEnabled(checked)
            }
        }

        RowLayout {
            width: parent.width
            spacing: 12
            Column {
                Layout.fillWidth: true
                spacing: 4
                LabelText {
                    text: card.s["scroll.elastic"]
                    font.bold: true
                }
                LabelText {
                    width: parent.width
                    text: card.s["scroll.elastic_hint"]
                    font.pixelSize: 12
                    color: card.theme.textSecondary
                    wrapMode: Text.WordWrap
                }
            }
            Switch {
                checked: card.settings.elastic
                Accessible.name: card.s["scroll.elastic"]
                Material.accent: card.theme.accent
                focusPolicy: Qt.StrongFocus
                onClicked: backend.setSmoothScrollElastic(checked)
            }
        }

        Rectangle {
            width: parent.width
            height: apps.implicitHeight + 20
            radius: 10
            color: card.theme.bgSubtle

            Column {
                id: apps
                anchors { left: parent.left; right: parent.right; top: parent.top; margins: 10 }
                RowLayout {
                    width: parent.width
                    LabelText {
                        Layout.fillWidth: true
                        Layout.leftMargin: 6
                        text: card.s["scroll.smooth_apps"]
                        font.bold: true
                    }
                    ActionButton {
                        text: "+  " + card.s["scroll.smooth_add"]
                        onClicked: backend.addSmoothScrollApp(card.s["scroll.smooth_add"])
                    }
                }
                LabelText {
                    visible: appList.count === 0
                    leftPadding: 6
                    bottomPadding: 5
                    text: card.s["scroll.smooth_empty"]
                    font.pixelSize: 12
                    color: card.theme.textSecondary
                }
                Repeater {
                    id: appList
                    model: backend.smoothScrollApps
                    delegate: RowLayout {
                        id: appRow
                        required property var modelData
                        width: apps.width
                        LabelText {
                            Layout.fillWidth: true
                            Layout.leftMargin: 6
                            text: appRow.modelData.label
                            elide: Text.ElideRight
                        }
                        Switch {
                            checked: appRow.modelData.enabled
                            Accessible.name: appRow.modelData.label + " · " + card.s["scroll.smooth"]
                            Material.accent: card.theme.accent
                            focusPolicy: Qt.StrongFocus
                            onClicked: backend.setSmoothScrollAppEnabled(appRow.modelData.id, checked)
                        }
                        ActionButton {
                            text: card.s["scroll.smooth_remove"]
                            Accessible.name: text + " " + appRow.modelData.label
                            Material.foreground: card.theme.textSecondary
                            onClicked: backend.removeSmoothScrollApp(appRow.modelData.id)
                        }
                    }
                }
            }
        }

        Repeater {
            model: [
                { key: "min_step", max: 100, step: 0.1, decimals: 1 },
                { key: "speed_gain", max: 10, step: 0.05, decimals: 2 },
                { key: "duration", max: 5, step: 0.05, decimals: 2 }
            ]
            delegate: Column {
                id: parameter
                required property var modelData
                width: content.width
                RowLayout {
                    width: parent.width
                    LabelText {
                        id: caption
                        Layout.fillWidth: true
                        text: card.s["scroll.smooth_" + parameter.modelData.key]
                    }
                    LabelText {
                        text: slider.value.toFixed(parameter.modelData.decimals)
                        color: card.theme.textSecondary
                    }
                }
                WheelSafeSlider {
                    id: slider
                    width: parent.width
                    from: 1
                    to: parameter.modelData.max
                    stepSize: parameter.modelData.step
                    value: card.settings[parameter.modelData.key]
                    accentColor: card.theme.accent
                    accentDimColor: card.theme.accentDim
                    trackColor: card.theme.border
                    Accessible.role: Accessible.Slider
                    Accessible.name: caption.text
                    activeFocusOnTab: true
                    Keys.onLeftPressed: backend.setSmoothScrollParameter(parameter.modelData.key, value - stepSize)
                    Keys.onRightPressed: backend.setSmoothScrollParameter(parameter.modelData.key, value + stepSize)
                    onPressedChanged: {
                        if (!pressed)
                            backend.setSmoothScrollParameter(parameter.modelData.key, value)
                    }
                    // Dragging assigns value, so refresh it explicitly on reset.
                    Connections {
                        target: backend
                        function onSmoothScrollChanged() {
                            if (!slider.pressed)
                                slider.value = backend.smoothScroll[parameter.modelData.key]
                        }
                    }
                }
            }
        }

        ActionButton {
            anchors.right: parent.right
            text: card.s["scroll.smooth_reset"]
            onClicked: backend.resetSmoothScrollParameters()
        }
    }
}
