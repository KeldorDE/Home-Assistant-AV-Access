# AV Access for Home Assistant

Custom Home Assistant integration for controlling AV Access HDMI matrix switches.

The integration provides native Home Assistant entities for controlling HDMI routing and other supported matrix functions.

![Showcase Quick Profiles](https://raw.githubusercontent.com/KeldorDE/Home-Assistant-AV-Access/refs/heads/main/docs/images/showcase-quick-profiles.png)

![Showcase EDID Select](https://raw.githubusercontent.com/KeldorDE/Home-Assistant-AV-Access/refs/heads/main/docs/images/showcase-edid-select.png)

## Features

* HDMI input selection for each output
* EDID selection and management
* HDCP support toggle for each input
* Audio mute toggle for each output
* CEC control for each output: manual power on/off, automatic power function and delay time
* Custom names for inputs and outputs, also available as sensors
* Native Home Assistant entities
* Configuration through the Home Assistant UI
* Local communication
* Installable through the Home Assistant Marketplace (HACS)

![Entities](https://raw.githubusercontent.com/KeldorDE/Home-Assistant-AV-Access/refs/heads/main/docs/images/entities.webp)

## Installation

### Marketplace / HACS

Since Home Assistant 2026.11, HACS is built into Home Assistant as the
**Marketplace**. On older versions, [HACS](https://hacs.xyz) has to be installed
beforehand.

The button opens the integration directly in your Home Assistant instance, in
the Marketplace or in HACS depending on your version:

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=KeldorDE&repository=Home-Assistant-AV-Access&category=integration)

Alternatively:

1. Open **Settings → Marketplace** (Home Assistant 2026.11 and later) or
   **HACS** in the sidebar (older versions).
2. Search for **AV Access** and open the integration.
3. Select **Download** and confirm the version that is offered.
4. Restart Home Assistant.

Updates are offered by the Marketplace or HACS like for any other integration.
Only tagged releases are offered as updates, never single commits of the default
branch.

### Manual installation

Copy the directory:

```text
custom_components/av_access
```

to:

```text
/config/custom_components/av_access
```

Restart Home Assistant afterwards.

### Adding the integration

After restarting Home Assistant, go to:

**Settings → Devices & services → Add integration → AV Access**

and enter the address of your AV Access HDMI matrix.

## Supported devices

Currently developed and tested with:

* AV Access 4KMX44-H2

Support for additional AV Access devices may be added in the future.

## Requirements

The integration needs Home Assistant 2025.8 or later. It talks to the matrix
directly over its Telnet port, so nothing else has to be installed. The matrix
only has to be reachable from Home Assistant.

## State updates

The integration sends one command at a time to the matrix, which answers in
less than a tenth of a second. This also holds while the configuration dialog
checks a matrix that is already set up and while the integration reloads. A
command issued from Home Assistant, such as switching an output, goes ahead of
the polling commands that are waiting.

The routing is polled every 3 seconds by default, as it is what somebody
switches at the front panel of the matrix or with the remote control, and a
poll of it is a single command. The interval can be changed in the
configuration dialog of the integration, next to the host and the port. EDID
and HDCP of every input and audio mute and the CEC settings of every output are
hardly ever changed at the matrix itself, so they are read once a minute. A
change made at the device is therefore visible after one interval for the
routing and after about a minute for the other settings. A command issued by Home Assistant shows its value
right away, before it is sent to the matrix, so the dashboard reacts at once
even while other commands are still waiting for their turn. The value the
matrix confirms replaces it, and a command that fails restores the previous
value, reports an error and reads the actual state right away. A command whose
connection fails is sent once more before that. The action itself, for example in a script, still
finishes only once the matrix has confirmed the command.

A single lost answer does not make the entities unavailable. They keep their
last state until three polls in a row have failed.

A change the integration finds during a poll was made at the front panel or with
the remote control, so it is reported to the logbook as "was changed at the
matrix" and the state change itself names the matrix as its origin. A change
Home Assistant itself performed keeps showing the user or the automation that
triggered it, also on the entities that follow it, such as the sensor with the
number of the routed input.

![Log Book](https://raw.githubusercontent.com/KeldorDE/Home-Assistant-AV-Access/main/docs/images/logbook.webp)

## Configuration

The integration is configured through the Home Assistant UI:

| Field | Required | Description |
| --- | --- | --- |
| Host | yes | Address of the AV Access HDMI matrix. |
| Port | yes | Telnet port of the matrix. Defaults to `23`. |
| Polling interval | yes | Seconds between two reads of the routing. Defaults to `3`, between `1` and `300`. The other settings are read once a minute. |

Model, firmware version, the number of inputs and outputs and the link to the
matrix web interface are read from the matrix, so the entities match the
connected device.

The list of EDIDs is read from the web interface of the matrix on port 80 while
the integration is set up or reconfigured, as it depends on the firmware. If
the web interface cannot be reached, the list of the 4KMX44-H2 is used instead,
a repair issue under **Settings → System → Repairs** says so, and the
integration tries again every 15 minutes and on every start until it succeeds.
The list is also read again on every start and when the matrix is back after an
outage, so it follows a firmware update. The entry of the web interface that
uploads an EDID file is not offered. An input that uses an uploaded EDID shows
its number, for example `EDID 15`.

The connection details can be changed later without losing the entities through
**Settings → Devices & services → AV Access → Reconfigure**. The address may
also change, for example after the matrix received a new IP address; the
entities keep their history as long as it is the same model.

### Naming the ports and EDIDs

Inputs, outputs and EDIDs can be given your own names through
**Settings → Devices & services → AV Access → Configure**.

An input name replaces `HDMI 1` and so on in the input selection of every
output. Leaving a field empty restores the default name, and every input name
must be unique.

A name is also used by the entities that control the port. An output named
`Living room` turns the select `Output 2` into `Output 2 - Living room`, and an
input named `Apple TV` turns `EDID - Input 1` into `EDID - Input 1 - Apple TV`
and `HDCP Input 1` into `HDCP Input 1 - Apple TV`. An output name is also added
to its audio mute switch and to its CEC entities. Ports without a name keep the
plain name. The name
sensors always keep their plain name, because they report the port name as
their state.

Every port also provides a name sensor, so a name can be used in a dashboard,
for example as a heading above the select of an output. Ports without a name
report `HDMI 1` or `Output 1`.

The EDID options are named by the matrix itself, for example
`4K@60Hz 5.1ch audio With HDR`. The section **EDIDs** of the same dialog has
one field per EDID, labelled with the name the matrix uses, to replace it with
a name of your own. Leaving a field empty restores the name of the matrix, and
every EDID name must be unique. Actions and automations select an EDID by the
name that is shown, so they have to be adapted after renaming one, unless they
select it by its number (see [Selecting by number](#selecting-by-number)).

If the matrix offers a different list of EDIDs, for example after a firmware
update, every name follows the EDID description it was given for. A name whose
description no longer exists is listed in a repair issue, so it can be checked
in the dialog; saving the dialog dismisses the issue.

Renaming a port only changes the name of its entities and the
options of a select, not the entity ID. To change the name or the entity ID of
a single entity, use the entity settings in Home Assistant.

### HDCP

Each input provides a switch that enables or disables HDCP support. The
switches are only created if the matrix reports its HDCP state, so a model
without HDCP commands simply has no HDCP entities.

### Audio mute

Each output provides a switch that mutes or unmutes its audio. The switch is
on while the audio is muted.

### CEC

Each output provides the CEC functions of the matrix, mirroring the CEC section
of its web interface:

* Two buttons that power the connected sink on or off over CEC. The matrix only
  passes the command on to the sink and never reports its power state, which is
  why these are buttons instead of a switch.
* A switch for the automatic CEC power function. While it is on, the matrix
  powers the sink off once the output has been without an active signal for the
  delay time.
* A number with the delay time in minutes, between 1 and 30 minutes.

The CEC entities are only created if the matrix reports its CEC state, so a
model without CEC commands simply has no CEC entities.

## Templates

Every output provides a diagnostic sensor with the number of the input that is
currently routed to it. It is the raw counterpart of the select, which reports
the name of the input.

Combined with it, the EDID that currently applies to an output can be resolved
without a helper entity:

```jinja
{% set input = states('sensor.4kmx44_h2_output_1_input_number') %}
{{ states('select.4kmx44_h2_edid_input_' ~ input) }}
```

### Selecting by number

The options of a select are the names that are shown, so an action that names
an input or an EDID breaks once it is renamed. The output selects therefore
provide the attribute `input_options` and the EDID selects the attribute
`edid_options`, which map the number of every input or EDID to its current
option. The number of an EDID is the one the matrix uses, and the attribute
shows the numbers of your matrix. An action that picks the option by number
keeps working after renaming:

```yaml
action: select.select_option
target:
  entity_id: select.4kmx44_h2_output_4
data:
  option: "{{ state_attr('select.4kmx44_h2_output_4', 'input_options')[2] }}"
```

```yaml
action: select.select_option
target:
  entity_id: select.4kmx44_h2_edid_input_2
data:
  option: "{{ state_attr('select.4kmx44_h2_edid_input_2', 'edid_options')[11] }}"
```

The `4kmx44_h2` part of the entity ID is derived from the model of the matrix,
so it looks different for another device. Check **Developer tools → States**
for the actual entity IDs of your matrix.

## Diagnostics

Device information and the current routing state can be downloaded through
**Settings → Devices & services → AV Access → Download diagnostics**.

Addresses are redacted, so the file can be attached to a bug report.

## License

This project is licensed under the MIT License.
