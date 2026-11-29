/* ==========================================================================
   PressPanel UI Library — Form Controls (Vue 3 Global Build, No-Build)
   Components: UiField, UiInput, UiTextarea, UiSelect, UiCheckbox, UiRadio, UiSwitch
   ========================================================================== */
(function (global) {
    'use strict';

    const UiField = {
        name: 'UiField',
        props: {
            label: { type: String, default: '' },
            hint: { type: String, default: '' },
            error: { type: String, default: '' },
            required: { type: Boolean, default: false }
        },
        template: `
            <div class="space-y-1.5">
                <label v-if="label" class="ui-label">
                    {{ label }}
                    <span v-if="required" class="text-error ml-0.5">*</span>
                </label>
                <slot></slot>
                <p v-if="error" class="ui-field-error">{{ error }}</p>
                <p v-else-if="hint" class="ui-caption">{{ hint }}</p>
            </div>
        `
    };

    const UiInput = {
        name: 'UiInput',
        props: {
            modelValue: { type: [String, Number], default: '' },
            type: { type: String, default: 'text' },
            placeholder: { type: String, default: '' },
            size: { type: String, default: 'md' }, // sm, md, lg
            disabled: { type: Boolean, default: false },
            readonly: { type: Boolean, default: false },
            error: { type: Boolean, default: false }
        },
        emits: ['update:modelValue'],
        template: `
            <input
                :type="type"
                :value="modelValue"
                :placeholder="placeholder"
                :disabled="disabled"
                :readonly="readonly"
                @input="$emit('update:modelValue', $event.target.value)"
                :class="[
                    'ui-input',
                    size === 'sm' ? 'ui-input-sm' : (size === 'lg' ? 'ui-input-lg' : ''),
                    error ? 'ui-input-error' : ''
                ]"
            />
        `
    };

    const UiTextarea = {
        name: 'UiTextarea',
        props: {
            modelValue: { type: String, default: '' },
            placeholder: { type: String, default: '' },
            rows: { type: [Number, String], default: 3 },
            disabled: { type: Boolean, default: false },
            error: { type: Boolean, default: false }
        },
        emits: ['update:modelValue'],
        template: `
            <textarea
                :rows="rows"
                :value="modelValue"
                :placeholder="placeholder"
                :disabled="disabled"
                @input="$emit('update:modelValue', $event.target.value)"
                :class="['ui-textarea', error ? 'ui-input-error' : '']"
            ></textarea>
        `
    };

    const UiSelect = {
        name: 'UiSelect',
        props: {
            modelValue: { type: [String, Number, Boolean], default: '' },
            options: { type: Array, default: () => [] }, // [{ label, value }]
            size: { type: String, default: 'md' },
            disabled: { type: Boolean, default: false },
            error: { type: Boolean, default: false }
        },
        emits: ['update:modelValue'],
        template: `
            <select
                :value="modelValue"
                :disabled="disabled"
                @change="$emit('update:modelValue', $event.target.value)"
                :class="[
                    'ui-select',
                    size === 'sm' ? 'ui-select-sm' : (size === 'lg' ? 'ui-select-lg' : ''),
                    error ? 'ui-input-error' : ''
                ]"
            >
                <slot>
                    <option v-for="opt in options" :key="opt.value" :value="opt.value">
                        {{ opt.label }}
                    </option>
                </slot>
            </select>
        `
    };

    const UiCheckbox = {
        name: 'UiCheckbox',
        props: {
            modelValue: { type: Boolean, default: false },
            label: { type: String, default: '' },
            disabled: { type: Boolean, default: false }
        },
        emits: ['update:modelValue'],
        template: `
            <label class="inline-flex items-center gap-2 cursor-pointer select-none" :class="{ 'opacity-55 cursor-not-allowed': disabled }">
                <input
                    type="checkbox"
                    class="ui-checkbox"
                    :checked="modelValue"
                    :disabled="disabled"
                    @change="$emit('update:modelValue', $event.target.checked)"
                />
                <span v-if="label || $slots.default" class="text-sm text-main">
                    <slot>{{ label }}</slot>
                </span>
            </label>
        `
    };

    const UiRadio = {
        name: 'UiRadio',
        props: {
            modelValue: { type: [String, Number, Boolean], default: '' },
            value: { type: [String, Number, Boolean], required: true },
            name: { type: String, default: '' },
            label: { type: String, default: '' },
            disabled: { type: Boolean, default: false }
        },
        emits: ['update:modelValue'],
        template: `
            <label class="inline-flex items-center gap-2 cursor-pointer select-none" :class="{ 'opacity-55 cursor-not-allowed': disabled }">
                <input
                    type="radio"
                    class="ui-radio"
                    :name="name"
                    :value="value"
                    :checked="modelValue === value"
                    :disabled="disabled"
                    @change="$emit('update:modelValue', value)"
                />
                <span v-if="label || $slots.default" class="text-sm text-main">
                    <slot>{{ label }}</slot>
                </span>
            </label>
        `
    };

    const UiSwitch = {
        name: 'UiSwitch',
        props: {
            modelValue: { type: Boolean, default: false },
            label: { type: String, default: '' },
            disabled: { type: Boolean, default: false }
        },
        emits: ['update:modelValue'],
        template: `
            <label class="inline-flex items-center gap-2.5 cursor-pointer select-none" :class="{ 'opacity-55 cursor-not-allowed': disabled }">
                <button
                    type="button"
                    role="switch"
                    :aria-checked="modelValue"
                    :data-checked="modelValue ? 'true' : 'false'"
                    :disabled="disabled"
                    @click="!disabled && $emit('update:modelValue', !modelValue)"
                    class="ui-switch"
                >
                    <span class="ui-switch-thumb"></span>
                </button>
                <span v-if="label || $slots.default" class="text-sm text-main">
                    <slot>{{ label }}</slot>
                </span>
            </label>
        `
    };

    global.PressPanelUI = global.PressPanelUI || {};
    Object.assign(global.PressPanelUI, {
        UiField,
        UiInput,
        UiTextarea,
        UiSelect,
        UiCheckbox,
        UiRadio,
        UiSwitch
    });
})(window);
