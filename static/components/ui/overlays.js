/* ==========================================================================
   PressPanel UI Library — Overlays, Tables & Feedback Helpers
   Components: UiModal, UiDrawer, UiTable
   Helpers: uiToast, uiConfirm, showToast, showAlert
   ========================================================================== */
(function (global) {
    'use strict';

    const { computed, nextTick, onMounted, onUnmounted, watch } = Vue;

    function refreshIcons() {
        if (global.lucide && typeof global.lucide.createIcons === 'function') {
            global.lucide.createIcons({ attrs: { 'stroke-width': 1.75 } });
        }
    }

    const UiModal = {
        name: 'UiModal',
        props: {
            open: { type: Boolean, default: false },
            title: { type: String, default: '' },
            size: { type: String, default: 'md' }, // sm, md, lg, xl
            closeOnBackdrop: { type: Boolean, default: true }
        },
        emits: ['close', 'update:open'],
        setup(props, { emit }) {
            const maxWidthClass = computed(() => {
                if (props.size === 'sm') return 'max-w-md';
                if (props.size === 'lg') return 'max-w-3xl';
                if (props.size === 'xl') return 'max-w-5xl';
                return 'max-w-xl';
            });
            const close = () => {
                emit('update:open', false);
                emit('close');
            };
            const onKeyDown = (e) => {
                if (e.key === 'Escape' && props.open) close();
            };
            onMounted(() => global.addEventListener('keydown', onKeyDown));
            onUnmounted(() => global.removeEventListener('keydown', onKeyDown));
            watch(() => props.open, (v) => {
                if (v) nextTick(refreshIcons);
            });
            return { maxWidthClass, close };
        },
        template: `
            <div v-if="open" class="ui-modal-backdrop" @click.self="closeOnBackdrop && close()">
                <div class="ui-modal-panel" :class="maxWidthClass" role="dialog" aria-modal="true">
                    <div class="px-5 py-4 border-b border-default flex items-center justify-between gap-3 shrink-0">
                        <slot name="header">
                            <h2 class="ui-h2 truncate">{{ title }}</h2>
                        </slot>
                        <button type="button" @click="close"
                            class="p-1.5 rounded-md text-muted hover:text-main hover:bg-surface-hover transition-colors cursor-pointer"
                            aria-label="Đóng">
                            <i data-lucide="x" class="w-4 h-4" stroke-width="1.75"></i>
                        </button>
                    </div>
                    <div class="p-5 overflow-y-auto custom-scrollbar flex-1">
                        <slot></slot>
                    </div>
                    <div v-if="$slots.footer" class="px-5 py-3.5 border-t border-default bg-surface-subtle flex items-center justify-end gap-2 shrink-0">
                        <slot name="footer"></slot>
                    </div>
                </div>
            </div>
        `
    };

    const UiDrawer = {
        name: 'UiDrawer',
        props: {
            open: { type: Boolean, default: false },
            title: { type: String, default: '' },
            widthClass: { type: String, default: 'max-w-lg' }
        },
        emits: ['close', 'update:open'],
        setup(props, { emit }) {
            const close = () => {
                emit('update:open', false);
                emit('close');
            };
            watch(() => props.open, (v) => {
                if (v) nextTick(refreshIcons);
            });
            return { close };
        },
        template: `
            <div v-if="open" class="fixed inset-0 z-50 flex justify-end bg-black/60 backdrop-blur-sm" @click.self="close">
                <aside class="w-full h-full bg-surface border-l border-default shadow-lg flex flex-col" :class="widthClass">
                    <div class="px-5 py-4 border-b border-default flex items-center justify-between gap-3 shrink-0">
                        <h3 class="ui-h3 truncate">{{ title }}</h3>
                        <button type="button" @click="close"
                            class="p-1.5 rounded-md text-muted hover:text-main hover:bg-surface-hover transition-colors cursor-pointer"
                            aria-label="Đóng">
                            <i data-lucide="x" class="w-4 h-4" stroke-width="1.75"></i>
                        </button>
                    </div>
                    <div class="p-5 overflow-y-auto custom-scrollbar flex-1">
                        <slot></slot>
                    </div>
                    <div v-if="$slots.footer" class="px-5 py-3.5 border-t border-default bg-surface-subtle flex items-center justify-end gap-2 shrink-0">
                        <slot name="footer"></slot>
                    </div>
                </aside>
            </div>
        `
    };

    const UiTable = {
        name: 'UiTable',
        props: {
            loading: { type: Boolean, default: false },
            empty: { type: Boolean, default: false },
            emptyTitle: { type: String, default: 'Chưa có dữ liệu' },
            emptyDescription: { type: String, default: '' },
            emptyIcon: { type: String, default: 'inbox' },
            page: { type: Number, default: 1 },
            totalPages: { type: Number, default: 1 }
        },
        emits: ['page-change'],
        template: `
            <div class="space-y-3">
                <ui-skeleton v-if="loading" variant="table" :rows="4"></ui-skeleton>
                <ui-empty-state v-else-if="empty" :icon="emptyIcon" :title="emptyTitle" :description="emptyDescription">
                    <slot name="empty-actions"></slot>
                </ui-empty-state>
                <div v-else class="ui-table-wrap">
                    <table class="ui-table">
                        <slot></slot>
                    </table>
                    <div v-if="totalPages > 1" class="px-4 py-3 border-t border-default bg-surface-subtle flex items-center justify-between text-xs text-sub">
                        <span>Trang {{ page }} / {{ totalPages }}</span>
                        <div class="flex items-center gap-1.5">
                            <button type="button" :disabled="page <= 1" @click="$emit('page-change', page - 1)" class="ui-btn ui-btn-outline ui-btn-sm">Trước</button>
                            <button type="button" :disabled="page >= totalPages" @click="$emit('page-change', page + 1)" class="ui-btn ui-btn-outline ui-btn-sm">Sau</button>
                        </div>
                    </div>
                </div>
            </div>
        `
    };

    // Unified Toast & Confirm Dialogs (Replaces native alert() / confirm())
    function uiToast(message, type, opts) {
        const icon = type || 'success';
        if (typeof global.Swal !== 'undefined') {
            return global.Swal.fire({
                toast: true,
                position: (opts && opts.position) || 'bottom-end',
                icon: icon,
                title: message,
                showConfirmButton: false,
                timer: (opts && opts.timer) || 2600,
                timerProgressBar: true
            });
        }
        console.log('[Toast:' + icon + ']', message);
    }

    function uiAlert(message, type) {
        const icon = type || 'info';
        if (typeof global.Swal !== 'undefined') {
            return global.Swal.fire({
                text: message,
                icon: icon,
                confirmButtonText: 'Đóng'
            });
        }
        console.log('[Alert:' + icon + ']', message);
    }

    async function uiConfirm(options) {
        const opts = typeof options === 'string' ? { message: options } : (options || {});
        const title = opts.title || 'Xác nhận thao tác';
        const message = opts.message || '';
        const confirmText = opts.confirmText || 'Xác nhận';
        const cancelText = opts.cancelText || 'Hủy';
        const variant = opts.variant || 'primary';
        const icon = opts.icon || (variant === 'danger' ? 'warning' : 'question');

        if (typeof global.Swal !== 'undefined') {
            const res = await global.Swal.fire({
                title: title,
                text: message,
                icon: icon,
                showCancelButton: true,
                confirmButtonText: confirmText,
                cancelButtonText: cancelText,
                reverseButtons: true,
                confirmButtonColor: variant === 'danger' ? '#dc2626' : '#2563eb'
            });
            return Boolean(res && res.isConfirmed);
        }
        return false;
    }

    global.uiToast = uiToast;
    global.uiAlert = uiAlert;
    global.uiConfirm = uiConfirm;
    global.showToast = uiToast;
    global.showAlert = uiAlert;

    global.PressPanelUI = global.PressPanelUI || {};
    Object.assign(global.PressPanelUI, {
        UiModal,
        UiDrawer,
        UiTable
    });
})(window);
