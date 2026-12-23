"""Select platform for the AV Access HDMI matrix integration."""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import AVAccessConfigEntry
from .const import (
    ATTR_EDID_OPTIONS,
    ATTR_INPUT_OPTIONS,
    TRANSLATION_KEY_INPUT_EDID,
    TRANSLATION_KEY_OUTPUT_INPUT,
    UNLISTED_EDID_OPTION,
)
from .coordinator import AVAccessCoordinator
from .entity import AVAccessEntity
from .labels import edid_options, input_options, values_by_option

# The coordinator handles all data updates, so the entities do not need to be
# updated in parallel.
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: AVAccessConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up AV Access HDMI matrix select entities."""
    coordinator = entry.runtime_data
    device = coordinator.device_info

    entities: list[SelectEntity] = [
        AVAccessOutputSelect(
            coordinator=coordinator,
            output=output,
        )
        for output in range(1, device.output_count + 1)
    ]

    entities.extend(
        AVAccessEdidSelect(
            coordinator=coordinator,
            input_number=input_number,
        )
        for input_number in range(1, device.input_count + 1)
    )

    async_add_entities(entities)


class AVAccessOutputSelect(AVAccessEntity, SelectEntity):
    """Select the HDMI input for a matrix output."""

    _attr_translation_key = TRANSLATION_KEY_OUTPUT_INPUT
    _reports_external_change = True

    # The mapping only changes with the names, which reloads the entry, so it
    # would only fill the database with copies.
    _unrecorded_attributes = frozenset({ATTR_INPUT_OPTIONS})

    def __init__(
        self,
        coordinator: AVAccessCoordinator,
        output: int,
    ) -> None:
        """Initialize the output select."""
        super().__init__(coordinator)

        self._output = output

        options = input_options(
            coordinator.config_entry.options,
            coordinator.device_info.input_count,
        )

        self._option_by_value = options
        self._value_by_option = values_by_option(options)

        self._attr_options = list(options.values())

        # An automation selecting an input by its name breaks when the input is
        # renamed, while its number stays.
        self._attr_extra_state_attributes = {ATTR_INPUT_OPTIONS: dict(options)}
        self._attr_unique_id = (
            f"{coordinator.config_entry.entry_id}_output_{output}_input"
        )

        self._name_after_output(output)

    @property
    def current_option(self) -> str | None:
        """Return the currently selected input."""
        value = self.coordinator.data["outputs"].get(self._output)

        if value is None:
            return None

        return self._option_by_value.get(value)

    async def async_select_option(self, option: str) -> None:
        """Select an HDMI input."""
        input_number = self._value_by_option.get(option)

        if input_number is None:
            raise ServiceValidationError(f"Unsupported input option: {option}")

        await self.coordinator.async_set_output(
            self._output,
            input_number,
            context=self._context,
        )


class AVAccessEdidSelect(AVAccessEntity, SelectEntity):
    """Select the EDID for a matrix input."""

    _attr_translation_key = TRANSLATION_KEY_INPUT_EDID
    _reports_external_change = True

    # Like the inputs of an output, the mapping only changes with a reload.
    _unrecorded_attributes = frozenset({ATTR_EDID_OPTIONS})

    def __init__(
        self,
        coordinator: AVAccessCoordinator,
        input_number: int,
    ) -> None:
        """Initialize the EDID select."""
        super().__init__(coordinator)

        self._input = input_number

        # The matrix names its EDIDs itself, so the options are its own
        # descriptions unless the user gave an EDID a name.
        options = edid_options(
            coordinator.config_entry.data,
            coordinator.config_entry.options,
        )

        self._option_by_value = options
        self._value_by_option = values_by_option(options)

        # The number is the value the matrix itself uses for an EDID, so it
        # survives renaming the EDID as well as a list that changes its order.
        self._attr_extra_state_attributes = {ATTR_EDID_OPTIONS: dict(options)}

        self._attr_unique_id = (
            f"{coordinator.config_entry.entry_id}_input_{input_number}_edid"
        )

        self._name_after_input(input_number)

    @property
    def options(self) -> list[str]:
        """Return the EDIDs to choose from.

        An input can use an EDID the list leaves out, such as one uploaded in
        the web interface. A select can only show one of its options, so that
        EDID is one of them for as long as the input uses it.
        """
        options = list(self._option_by_value.values())

        if (unlisted := self._unlisted_option) is not None:
            options.append(unlisted)

        return options

    @property
    def _unlisted_option(self) -> str | None:
        """Return the option of the current EDID if the list leaves it out."""
        value = self.coordinator.data["edid"].get(self._input)

        if value is None or value in self._option_by_value:
            return None

        return UNLISTED_EDID_OPTION.format(value=value)

    @property
    def current_option(self) -> str | None:
        """Return the currently selected EDID."""
        value = self.coordinator.data["edid"].get(self._input)

        if value is None:
            return None

        return self._option_by_value.get(value) or self._unlisted_option

    async def async_select_option(self, option: str) -> None:
        """Select an EDID."""
        # The input already uses this EDID, and the matrix may not accept its
        # number as a command.
        if option == self._unlisted_option:
            return

        edid = self._value_by_option.get(option)

        if edid is None:
            raise ServiceValidationError(f"Unsupported EDID option: {option}")

        await self.coordinator.async_set_edid(
            self._input,
            edid,
            context=self._context,
        )
