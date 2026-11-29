/* ==========================================================================
   PressPanel UI Library — Primitives (Vue 3 Global Build, No-Build)
   Components: UiIcon, UiPageHeader, UiButton, UiCard, UiBadge, UiAvatar,
               UiAlert, UiSkeleton, UiEmptyState
   ========================================================================== */
(function (global) {
    'use strict';

    const { nextTick, onMounted, onUpdated, ref, computed } = Vue;

    function refreshLucideIcons() {
        if (global.lucide && typeof global.lucide.createIcons === 'function') {
            global.lucide.createIcons({ attrs: { 'stroke-width': 1.75 } });
        }
    }

    const UiIcon = {
        name: 'UiIcon',
        props: {
            name: { type: String, required: true },
            size: { type: [String, Number], default: 16 },
            className: { type: String, default: '' }
        },
        setup(props) {
            const sizeClass = computed(() => {
                const s = String(props.size);
                if (s === '24' || s === 'lg') return 'w-6 h-6';
                if (s === '20' || s === 'md') return 'w-5 h-5';
                if (s === '14' || s === 'xs') return 'w-3.5 h-3.5';
                return 'w-4 h-4';
            });
            onMounted(() => nextTick(refreshLucideIcons));
            onUpdated(() => nextTick(refreshLucideIcons));
            return { sizeClass };
        },
        template: `<i :data-lucide="name" :class="[sizeClass, 'shrink-0', className]" stroke-width="1.75"></i>`
    };

    const UiPageHeader = {
        name: 'UiPageHeader',
        props: {
            title: { type: String, required: true },
            description: { type: String, default: '' },
            icon: { type: String, default: '' },
            badge: { type: String, default: '' },
            breadcrumbs: { type: Array, default: () => [] }
        },
        emits: ['navigate'],
        setup() {
            onMounted(() => nextTick(refreshLucideIcons));
            onUpdated(() => nextTick(refreshLucideIcons));
            return {};
        },
        template: `
            <div class="ui-page-header">
                <div class="min-w-0 flex-1">
                    <nav v-if="breadcrumbs && breadcrumbs.length" aria-label="Breadcrumb" class="flex items-center gap-1.5 text-xs text-muted mb-1">
                        <template v-for="(crumb, idx) in breadcrumbs" :key="idx">
                            <button v-if="crumb.onClick || crumb.tab" type="button"
                                @click="crumb.onClick ? crumb.onClick() : $emit('navigate', crumb.tab)"
                                class="hover:text-main transition-colors cursor-pointer">
                                {{ crumb.label }}
                            </button>
                            <span v-else class="text-sub font-medium">{{ crumb.label }}</span>
                            <span v-if="idx < breadcrumbs.length - 1" class="text-muted">/</span>
                        </template>
                    </nav>
                    <div class="ui-page-header-left">
                        <span v-if="icon" class="ui-page-icon">
                            <i :data-lucide="icon" class="w-4 h-4" stroke-width="1.75"></i>
                        </span>
                        <div class="min-w-0">
                            <div class="flex items-center gap-2 flex-wrap">
                                <h1 class="ui-h1 truncate">{{ title }}</h1>
                                <span v-if="badge" class="ui-badge ui-badge-info">{{ badge }}</span>
                            </div>
                            <p v-if="description" class="ui-page-desc">{{ description }}</p>
                        </div>
                    </div>
                </div>
                <div v-if="$slots.actions" class="ui-page-header-actions">
                    <slot name="actions"></slot>
                </div>
            </div>
        `
    };

    const UiButton = {
        name: 'UiButton',
        props: {
            variant: { type: String, default: 'primary' }, // primary, secondary, outline, ghost, danger
            size: { type: String, default: 'md' }, // sm, md, lg
            type: { type: String, default: 'button' },
            loading: { type: Boolean, default: false },
            disabled: { type: Boolean, default: false },
            icon: { type: String, default: '' }
        },
        emits: ['click'],
        setup(props) {
            const btnClass = computed(() => [
                'ui-btn',
                `ui-btn-${props.variant}`,
                `ui-btn-${props.size}`,
                props.loading ? 'ui-btn-loading' : ''
            ]);
            onMounted(() => nextTick(refreshLucideIcons));
            onUpdated(() => nextTick(refreshLucideIcons));
            return { btnClass };
        },
        template: `
            <button :type="type" :disabled="disabled || loading" :class="btnClass" @click="$emit('click', $event)">
                <span v-if="loading" class="w-3.5 h-3.5 border-2 border-current border-t-transparent rounded-full animate-spin"></span>
                <i v-else-if="icon" :data-lucide="icon" class="w-4 h-4 shrink-0" stroke-width="1.75"></i>
                <slot></slot>
            </button>
        `
    };

    const UiCard = {
        name: 'UiCard',
        props: {
            title: { type: String, default: '' },
            subtitle: { type: String, default: '' },
            hoverable: { type: Boolean, default: false },
            noPadding: { type: Boolean, default: false }
        },
        template: `
            <section class="ui-card overflow-hidden" :class="{ 'ui-card-hover': hoverable }">
                <div v-if="title || $slots.header || $slots.actions"
                    class="px-5 py-4 border-b border-default flex items-center justify-between gap-3">
                    <slot name="header">
                        <div class="min-w-0">
                            <h3 v-if="title" class="ui-h3 truncate">{{ title }}</h3>
                            <p v-if="subtitle" class="ui-small text-muted mt-0.5">{{ subtitle }}</p>
                        </div>
                    </slot>
                    <div v-if="$slots.actions" class="flex items-center gap-2 shrink-0">
                        <slot name="actions"></slot>
                    </div>
                </div>
                <div :class="noPadding ? '' : 'p-4 sm:p-5'">
                    <slot></slot>
                </div>
                <div v-if="$slots.footer" class="px-5 py-3 border-t border-default bg-surface-subtle">
                    <slot name="footer"></slot>
                </div>
            </section>
        `
    };

    const UiBadge = {
        name: 'UiBadge',
        props: {
            variant: { type: String, default: 'neutral' }, // neutral, success, warning, error, info
            dot: { type: Boolean, default: false }
        },
        template: `
            <span class="ui-badge" :class="'ui-badge-' + variant">
                <span v-if="dot" class="w-1.5 h-1.5 rounded-full bg-current"></span>
                <slot></slot>
            </span>
        `
    };

    const UiAvatar = {
        name: 'UiAvatar',
        props: {
            name: { type: String, default: 'U' },
            src: { type: String, default: '' },
            size: { type: String, default: 'md' } // sm, md, lg
        },
        setup(props) {
            const initials = computed(() => (props.name || 'U').trim().slice(0, 2).toUpperCase());
            const sizeClass = computed(() => {
                if (props.size === 'sm') return 'w-7 h-7 text-[11px]';
                if (props.size === 'lg') return 'w-12 h-12 text-base';
                return 'w-9 h-9 text-xs';
            });
            return { initials, sizeClass };
        },
        template: `
            <div class="ui-avatar" :class="sizeClass">
                <img v-if="src" :src="src" :alt="name" class="w-full h-full object-cover" />
                <span v-else>{{ initials }}</span>
            </div>
        `
    };

    const UiAlert = {
        name: 'UiAlert',
        props: {
            variant: { type: String, default: 'info' }, // info, success, warning, error
            title: { type: String, default: '' },
            dismissible: { type: Boolean, default: false }
        },
        emits: ['close'],
        setup(props) {
            const visible = ref(true);
            const iconName = computed(() => {
                if (props.variant === 'success') return 'check-circle-2';
                if (props.variant === 'warning') return 'alert-triangle';
                if (props.variant === 'error') return 'alert-circle';
                return 'info';
            });
            onMounted(() => nextTick(refreshLucideIcons));
            return { visible, iconName };
        },
        template: `
            <div v-if="visible" class="ui-alert" :class="'ui-alert-' + variant" role="alert">
                <i :data-lucide="iconName" class="w-5 h-5 shrink-0 mt-0.5" stroke-width="1.75"></i>
                <div class="flex-1 min-w-0">
                    <div v-if="title" class="font-semibold text-sm mb-0.5">{{ title }}</div>
                    <div class="text-sm text-sub"><slot></slot></div>
                </div>
                <button v-if="dismissible" type="button" @click="visible = false; $emit('close')"
                    class="text-muted hover:text-main p-1 rounded transition-colors cursor-pointer" aria-label="Đóng">
                    <i data-lucide="x" class="w-4 h-4" stroke-width="1.75"></i>
                </button>
            </div>
        `
    };

    const UiSkeleton = {
        name: 'UiSkeleton',
        props: {
            variant: { type: String, default: 'list' }, // list, card, table
            rows: { type: Number, default: 4 }
        },
        template: `
            <div v-if="variant === 'card'" class="grid grid-cols-1 md:grid-cols-3 gap-4">
                <div v-for="i in rows" :key="i" class="ui-card p-5 space-y-3">
                    <div class="ui-skeleton h-4 w-1/3"></div>
                    <div class="ui-skeleton h-8 w-2/3"></div>
                    <div class="ui-skeleton h-3 w-full"></div>
                </div>
            </div>
            <div v-else-if="variant === 'table'" class="ui-card p-4 space-y-3">
                <div class="ui-skeleton h-9 w-full"></div>
                <div v-for="i in rows" :key="i" class="ui-skeleton h-12 w-full"></div>
            </div>
            <div v-else class="space-y-3">
                <div v-for="i in rows" :key="i" class="ui-skeleton h-4 w-full"></div>
            </div>
        `
    };

    const UiEmptyState = {
        name: 'UiEmptyState',
        props: {
            icon: { type: String, default: 'inbox' },
            title: { type: String, default: 'Chưa có dữ liệu' },
            description: { type: String, default: '' },
            actionText: { type: String, default: '' }
        },
        emits: ['action'],
        setup() {
            onMounted(() => nextTick(refreshLucideIcons));
            onUpdated(() => nextTick(refreshLucideIcons));
            return {};
        },
        template: `
            <div class="ui-empty-state">
                <div class="w-12 h-12 rounded-full bg-primary/10 text-primary flex items-center justify-center mb-3">
                    <i :data-lucide="icon" class="w-6 h-6" stroke-width="1.75"></i>
                </div>
                <h3 class="ui-h3 mb-1">{{ title }}</h3>
                <p v-if="description" class="ui-small text-muted max-w-md mb-4">{{ description }}</p>
                <div v-if="$slots.default || actionText" class="flex items-center gap-2">
                    <slot>
                        <button v-if="actionText" type="button" @click="$emit('action')" class="ui-btn ui-btn-primary ui-btn-sm">
                            {{ actionText }}
                        </button>
                    </slot>
                </div>
            </div>
        `
    };

    global.PressPanelUI = global.PressPanelUI || {};
    Object.assign(global.PressPanelUI, {
        UiIcon,
        UiPageHeader,
        UiButton,
        UiCard,
        UiBadge,
        UiAvatar,
        UiAlert,
        UiSkeleton,
        UiEmptyState
    });
})(window);
