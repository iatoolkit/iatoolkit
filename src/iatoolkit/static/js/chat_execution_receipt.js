/**
 * What an answer did to get there (the execution receipt).
 *
 * Under an answer that used tools, unless the company turned it off
 * (`parameters.chat_execution_receipt: false`), a link "Cómo se obtuvo · N pasos"
 * opens a side panel with the turn's steps in order: each tool, how it ended,
 * the arguments that matter (SQL in a code block) and, folded, the start of
 * what it returned. The receipt is read from what the turn recorded
 * (GET /api/queries/<id>/receipt), only when the panel opens.
 *
 * Unless the company also turned off `parameters.chat_execution_receipt_summary`,
 * the panel offers "Explicar en palabras": a system agent tells the steps in a
 * few sentences (POST /api/queries/<id>/receipt/summary), each linking to the
 * steps behind it. The steps stay below: the sentences never replace them.
 *
 * Other pages draw the same steps (the admin's monitoring inspector):
 *   IATExecutionReceipt.renderView(receipt, { raw: true }) -> jQuery element
 *   IATExecutionReceipt.highlightStep(container, index)
 * With raw, a step that carries `raw` (GET .../monitoring/queries/<id>/receipt)
 * also offers its arguments as JSON. Styles: styles/execution_receipt.css.
 *
 * A deployment or tenant can draw its own tools:
 *   window.IATReceiptRenderers['my_tool'] = (step) => element | null
 * The function returns a DOM/jQuery element shown as the step's detail, or
 * null for the default.
 */
(function (global) {
    'use strict';

    global.IATReceiptRenderers = global.IATReceiptRenderers || {};

    const cache = new Map();
    // How much of a query a step shows before "Ver consulta completa".
    const CODE_PREVIEW_LINES = 8;
    const CODE_PREVIEW_CHARS = 480;
    const explanations = new Map();
    let panel = null;
    let offcanvas = null;
    let current = null;

    function t(key, fallback, values) {
        let text = fallback;
        if (typeof global.t_js === 'function') {
            const value = global.t_js(key);
            if (value && value !== key) text = value;
        }
        if (values) {
            Object.keys(values).forEach((name) => { text = text.split(`{${name}}`).join(values[name]); });
        }
        return text;
    }

    function enabled() {
        return global.chatExecutionReceiptEnabled === true;
    }

    function summaryEnabled() {
        return enabled() && global.chatExecutionReceiptSummaryEnabled === true;
    }

    /** What the person reads for a tool: its past-tense label, or its name made readable. */
    function toolLabel(name) {
        const raw = String(name || '').trim();
        const label = t('receipt_tool_' + raw, null);
        if (label) return label;
        const readable = raw.replace(/^iat_/, '').replace(/[_\-.]+/g, ' ').replace(/\s+/g, ' ').trim();
        return readable ? readable.charAt(0).toUpperCase() + readable.slice(1) : raw;
    }

    function fieldLabel(name) {
        const readable = String(name || '').replace(/[_\-.]+/g, ' ').trim();
        return readable ? readable.charAt(0).toUpperCase() + readable.slice(1) : '';
    }

    /** A number in the chat's language: the page's lang is fixed, the translations are not. */
    function formatNumber(value, decimals) {
        const number = Number(value) || 0;
        const [whole, fraction] = (decimals === undefined ? String(Math.round(number)) : number.toFixed(decimals)).split('.');
        const grouped = whole.replace(/\B(?=(\d{3})+(?!\d))/g, t('receipt_thousands_separator', '.'));
        return fraction ? `${grouped}${t('receipt_decimal_separator', ',')}${fraction}` : grouped;
    }

    function formatMs(ms) {
        const seconds = (Number(ms) || 0) / 1000;
        return seconds < 60 ? `${formatNumber(seconds, 1)} s` : `${Math.round(seconds)} s`;
    }

    function receiptUrl(queryId) {
        const base = (global.iatoolkit_base_url || '').replace(/\/+$/, '');
        const company = (global.companyShortName || '').replace(/^\/+|\/+$/g, '');
        return `${base}/${company}/api/queries/${encodeURIComponent(queryId)}/receipt`;
    }

    /** The explanation in words, written once and kept (here and on the server). */
    async function loadExplanation(queryId) {
        if (explanations.has(queryId)) return explanations.get(queryId);
        const response = await fetch(`${receiptUrl(queryId)}/summary`, {
            method: 'POST', credentials: 'include',
            headers: { 'Content-Type': 'application/json' }, body: '{}',
        });
        let data = null;
        try { data = await response.json(); } catch (e) { data = null; }
        if (!response.ok || !data || !data.explanation) {
            const error = new Error(`explanation ${response.status}`);
            error.userMessage = data && data.error_message;
            throw error;
        }
        if (data.explanation.complete !== false) explanations.set(queryId, data.explanation);
        return data.explanation;
    }

    async function load(queryId) {
        if (cache.has(queryId)) return cache.get(queryId);
        const response = await fetch(receiptUrl(queryId), { method: 'GET', credentials: 'include' });
        if (!response.ok) throw new Error(`receipt ${response.status}`);
        const data = await response.json();
        const receipt = data && data.receipt;
        if (!receipt) throw new Error('receipt missing');
        cache.set(queryId, receipt);
        return receipt;
    }

    // ------------------------------------------------------------------ panel
    function ensurePanel() {
        if (panel) return panel;
        panel = $(`
            <div class="offcanvas offcanvas-end receipt-panel" tabindex="-1" aria-labelledby="receipt-panel-title">
                <div class="offcanvas-header">
                    <h5 class="offcanvas-title" id="receipt-panel-title"></h5>
                    <button type="button" class="btn-close" data-bs-dismiss="offcanvas"></button>
                </div>
                <div class="offcanvas-body"></div>
            </div>
        `);
        panel.find('.offcanvas-title').text(t('receipt_title', 'Cómo se obtuvo'));
        panel.find('.btn-close').attr('aria-label', t('receipt_close', 'Cerrar'));
        $('body').append(panel);
        offcanvas = new bootstrap.Offcanvas(panel[0]);
        return panel;
    }

    function chip(text, extraClass) {
        return $('<span>').addClass('receipt-chip').addClass(extraClass || '').text(text);
    }

    function renderSummary(summary) {
        const row = $('<div>').addClass('receipt-summary');
        if (summary.model) row.append(chip(summary.model));
        if (summary.response_time_s !== undefined) row.append(chip(`${formatNumber(summary.response_time_s)} s`));
        if (summary.total_tokens) row.append(chip(t('receipt_tokens', '{n} tokens', { n: formatNumber(summary.total_tokens) })));
        if (summary.cost_usd !== undefined) row.append(chip(`US$ ${formatNumber(summary.cost_usd, 4)}`));
        const tools = summary.tool_call_count || 0;
        row.append(chip(tools === 1 ? t('receipt_tools_one', '1 tool') : t('receipt_tools', '{n} tools', { n: tools })));
        const errors = summary.tool_error_count || 0;
        if (errors) {
            row.append(chip(errors === 1 ? t('receipt_errors_one', '1 error') : t('receipt_errors', '{n} errores', { n: errors }), 'is-error'));
        }
        const block = $('<div>').append(row);
        if (summary.stop_reason) {
            const reason = t('receipt_stop_' + summary.stop_reason, summary.stop_reason);
            block.append($('<div>').addClass('receipt-stop').text(reason));
        }
        return block;
    }

    function renderDefaultDetail(step) {
        const detail = $('<div>');
        (step.fields || []).forEach((field) => {
            detail.append($('<div>').addClass('receipt-field').append(
                $('<span>').addClass('receipt-field-name').text(fieldLabel(field.name)),
                $('<span>').addClass('receipt-field-value').text(field.value)
            ));
        });
        if (step.code && step.code.text) {
            const code = $('<pre>').addClass('receipt-code').append($('<code>').text(step.code.text));
            detail.append(code);
            // A long query is shown cut, not in a box that scrolls inside the panel.
            const lines = step.code.text.split('\n').length;
            if (lines > CODE_PREVIEW_LINES || step.code.text.length > CODE_PREVIEW_CHARS) {
                code.addClass('is-collapsed');
                const toggle = $('<button type="button">').addClass('receipt-toggle')
                    .attr('aria-expanded', 'false')
                    .append($('<i>').addClass('bi bi-chevron-down').attr('aria-hidden', 'true'),
                        $('<span>').text(t('receipt_show_code', 'Ver consulta completa')));
                toggle.on('click', () => {
                    const open = code.hasClass('is-collapsed');
                    code.toggleClass('is-collapsed', !open);
                    toggle.attr('aria-expanded', open ? 'true' : 'false');
                    toggle.find('i').attr('class', open ? 'bi bi-chevron-up' : 'bi bi-chevron-down');
                    toggle.find('span').text(open ? t('receipt_hide_code', 'Mostrar menos')
                        : t('receipt_show_code', 'Ver consulta completa'));
                });
                detail.append(toggle);
            }
        }
        return detail;
    }

    function toggleBlock(block, showKey, showFallback, hideKey, hideFallback) {
        block.hide();
        const toggle = $('<button type="button">').addClass('receipt-toggle')
            .attr('aria-expanded', 'false')
            .append($('<i>').addClass('bi bi-chevron-down').attr('aria-hidden', 'true'),
                $('<span>').text(t(showKey, showFallback)));
        toggle.on('click', () => {
            const open = !block.is(':visible');
            block.toggle(open);
            toggle.attr('aria-expanded', open ? 'true' : 'false');
            toggle.find('i').attr('class', open ? 'bi bi-chevron-up' : 'bi bi-chevron-down');
            toggle.find('span').text(open ? t(hideKey, hideFallback) : t(showKey, showFallback));
        });
        return toggle;
    }

    function renderStep(step, options) {
        const failed = step.status === 'error';
        const item = $('<li>').addClass('receipt-step').toggleClass('is-error', failed)
            .attr('data-receipt-step', step.index);
        item.append($('<span>').addClass('receipt-step-index').text(step.index));

        const body = $('<div>').addClass('receipt-step-body');
        const header = $('<div>').addClass('receipt-step-header');
        header.append($('<span>').addClass('receipt-step-title').text(toolLabel(step.tool)).attr('title', step.tool));
        header.append($('<span>').addClass('receipt-step-status')
            .text(`${t(failed ? 'receipt_status_error' : 'receipt_status_ok', failed ? 'error' : 'ok')} · ${formatMs(step.ms)}`));
        body.append(header);

        let custom = null;
        const renderer = global.IATReceiptRenderers[step.tool];
        if (typeof renderer === 'function') {
            try {
                custom = renderer(step);
            } catch (e) {
                console.warn('receipt renderer failed for', step.tool, e);
            }
        }
        body.append(custom ? $(custom) : renderDefaultDetail(step));

        if (step.excerpt) {
            const excerpt = $('<pre>').addClass('receipt-excerpt').text(step.excerpt);
            body.append(toggleBlock(excerpt, 'receipt_show_result', 'Ver resultado',
                'receipt_hide_result', 'Ocultar resultado'), excerpt);
        }
        if (options && options.raw && step.raw) {
            const raw = $('<pre>').addClass('receipt-raw').text(JSON.stringify(step.raw.arguments, null, 2));
            body.append($('<div>').append(toggleBlock(raw, 'receipt_show_raw', 'Ver JSON de los argumentos',
                'receipt_hide_raw', 'Ocultar JSON')), raw);
        }
        item.append(body);
        return item;
    }

    function renderSources(sources) {
        if (!sources || !sources.length) return null;
        const block = $('<div>').addClass('receipt-sources');
        block.append($('<div>').addClass('receipt-section-title').text(t('receipt_sources', 'Fuentes usadas')));
        const list = $('<div>').addClass('receipt-source-list');
        sources.forEach((source) => {
            const kind = t('receipt_source_' + source.kind, source.kind);
            list.append(chip(`${kind}: ${source.label}`).attr('title', kind));
        });
        return block.append(list);
    }

    // ------------------------------------------------------------- in words
    function showStep(index) {
        highlightStep(panel, index);
    }

    function highlightStep(container, index) {
        const step = $(container).find(`[data-receipt-step="${Number(index)}"]`);
        if (!step.length) return;
        step[0].scrollIntoView({ behavior: 'smooth', block: 'center' });
        step.addClass('is-highlighted');
        setTimeout(() => step.removeClass('is-highlighted'), 1600);
    }

    function renderSentences(block, explanation) {
        block.empty().addClass('has-sentences').append($('<div>').addClass('receipt-explain-title').append(
            $('<i>').addClass('bi bi-stars').attr('aria-hidden', 'true'),
            $('<span>').text(t('receipt_summary_title', 'En palabras'))));
        const sentences = (explanation && explanation.sentences) || [];
        if (explanation && explanation.complete === false) {
            block.append($('<div>').addClass('receipt-explain-note').text(
                t('receipt_summary_incomplete', 'No se pudo explicar con citas a los pasos. Revisa los pasos de abajo.')));
        }
        if (!sentences.length) return;
        const list = $('<ul>').addClass('receipt-explain-list');
        sentences.forEach((sentence) => {
            const item = $('<li>').toggleClass('is-error', sentence.kind === 'error' || sentence.kind === 'stopped');
            item.append($('<span>').text(sentence.text));
            (sentence.steps || []).forEach((index) => {
                item.append(' ', $('<button type="button">').addClass('receipt-cite')
                    .text(t('receipt_summary_step', 'paso {n}', { n: index }))
                    .on('click', () => showStep(index)));
            });
            list.append(item);
        });
        block.append(list);
        if (explanation.complete !== false) {
            block.append($('<div>').addClass('receipt-explain-note').text(
                t('receipt_summary_note', 'Escrito por un modelo a partir de los pasos de abajo; cada frase enlaza a los pasos que la respaldan.')));
        }
    }

    function renderExplain(queryId) {
        const block = $('<div>').addClass('receipt-explain');
        if (explanations.has(queryId)) {
            renderSentences(block, explanations.get(queryId));
            return block;
        }
        const trigger = $('<button type="button">').addClass('receipt-explain-button')
            .append(
                $('<span>').addClass('receipt-explain-icon').append($('<i>').addClass('bi bi-stars').attr('aria-hidden', 'true')),
                $('<span>').addClass('receipt-explain-text').append(
                    $('<span>').addClass('receipt-explain-label').text(t('receipt_summary_explain', 'Explicar en palabras')),
                    $('<span>').addClass('receipt-explain-hint').text(
                        t('receipt_summary_hint', 'La IA resume estos pasos en pocas frases, citando cada uno.'))),
                $('<i>').addClass('bi bi-arrow-right-short receipt-explain-arrow').attr('aria-hidden', 'true'));
        trigger.on('click', async () => {
            trigger.prop('disabled', true);
            block.find('.receipt-explain-status').remove();
            const status = $('<div>').addClass('receipt-explain-status receipt-loading')
                .text(t('receipt_summary_loading', 'Escribiendo la explicación…'));
            block.append(status);
            try {
                const explanation = await loadExplanation(queryId);
                if (current === queryId) renderSentences(block, explanation);
            } catch (e) {
                console.warn('receipt: could not explain', queryId, e);
                trigger.prop('disabled', false);
                status.removeClass('receipt-loading').addClass('receipt-error')
                    .text(e.userMessage || t('receipt_summary_error', 'No se pudo escribir la explicación. Los pasos siguen abajo.'));
            }
        });
        return block.append(trigger);
    }

    function renderStepList(receipt, options) {
        const steps = $('<ol>').addClass('receipt-steps');
        (receipt.steps || []).forEach((step) => steps.append(renderStep(step, options)));
        return steps;
    }

    function renderNote() {
        return $('<div>').addClass('receipt-note').text(
            t('receipt_note', 'Generado a partir de lo que registró la ejecución, no de lo que el agente dice de sí mismo.'));
    }

    /** The receipt drawn on another page: summary, steps, sources. */
    function renderView(receipt, options) {
        const view = $('<div>').addClass('receipt-view');
        if (!receipt) return view;
        view.append(renderSummary(receipt.summary || {}), renderStepList(receipt, options || {}));
        const sources = renderSources(receipt.sources);
        if (sources) view.append(sources);
        return view.append(renderNote());
    }

    function render(receipt) {
        const body = ensurePanel().find('.offcanvas-body').empty();
        body.append(renderSummary(receipt.summary || {}));
        if (summaryEnabled() && (receipt.steps || []).length) body.append(renderExplain(receipt.query_id));
        body.append(renderStepList(receipt, {}));
        const sources = renderSources(receipt.sources);
        if (sources) body.append(sources);
        body.append(renderNote());
    }

    async function open(queryId) {
        ensurePanel();
        current = queryId;
        const body = panel.find('.offcanvas-body').empty()
            .append($('<div>').addClass('receipt-loading').text(t('receipt_loading', 'Cargando…')));
        offcanvas.show();
        try {
            const receipt = await load(queryId);
            if (current === queryId) render(receipt);
        } catch (e) {
            console.warn('receipt: could not load', queryId, e);
            if (current === queryId) {
                body.empty().append($('<div>').addClass('receipt-error').text(t('receipt_error', 'No se pudo cargar el detalle.')));
            }
        }
    }

    // ------------------------------------------------------------------ link
    /** How many tools the turn ran: from its stats live, from its activity reopened. */
    function stepCount(responseData) {
        if (!responseData) return 0;
        const stats = responseData.stats;
        if (stats && Number.isFinite(Number(stats.tool_call_count))) return Number(stats.tool_call_count);
        if (Number.isFinite(Number(responseData.tool_call_count))) return Number(responseData.tool_call_count);
        return 0;
    }

    /** The "how it was obtained" button for an answer, or null when it has none. */
    function button(responseData) {
        if (!enabled() || !responseData || !responseData.query_id) return null;
        const count = stepCount(responseData);
        if (count < 1) return null;
        const steps = count === 1 ? t('receipt_steps_one', '1 paso') : t('receipt_steps_many', '{n} pasos', { n: count });
        const label = `${t('receipt_open', 'Cómo se obtuvo')} · ${steps}`;
        const queryId = responseData.query_id;
        return $('<button type="button">').addClass('answer-action answer-action-receipt')
            .attr({ title: label, 'aria-label': label })
            .append($('<i>').addClass('bi bi-signpost-split').attr('aria-hidden', 'true'), $('<span>').text(label))
            .on('click', () => open(queryId));
    }

    global.IATExecutionReceipt = { button, open, stepCount, renderView, highlightStep, toolLabel };
})(window);
