/* ==========================================================================
   PressPanel UI Library — Global Component Registration
   ========================================================================== */
(function (global) {
    'use strict';

    global.registerPressPanelUI = function registerPressPanelUI(app) {
        const lib = global.PressPanelUI || {};
        const map = {
            'ui-icon': lib.UiIcon,
            'ui-page-header': lib.UiPageHeader,
            'ui-button': lib.UiButton,
            'ui-card': lib.UiCard,
            'ui-badge': lib.UiBadge,
            'ui-avatar': lib.UiAvatar,
            'ui-alert': lib.UiAlert,
            'ui-skeleton': lib.UiSkeleton,
            'ui-empty-state': lib.UiEmptyState,
            'ui-field': lib.UiField,
            'ui-input': lib.UiInput,
            'ui-textarea': lib.UiTextarea,
            'ui-select': lib.UiSelect,
            'ui-checkbox': lib.UiCheckbox,
            'ui-radio': lib.UiRadio,
            'ui-switch': lib.UiSwitch,
            'ui-modal': lib.UiModal,
            'ui-drawer': lib.UiDrawer,
            'ui-table': lib.UiTable
        };
        Object.keys(map).forEach((name) => {
            if (map[name]) {
                app.component(name, map[name]);
            }
        });
    };
})(window);
