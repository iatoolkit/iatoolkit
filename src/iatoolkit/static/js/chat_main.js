// Global variables for request management
let isRequestInProgress = false;
let abortController = null;
let selectedPrompt = null; // Will hold a lightweight prompt object

// Allowlist-style sanitizer for the HTML answer returned by the backend. The
// server already sanitizes it (LLMClientService.format_html -> nh3), but this is
// the last line before .append()/.html() parse it into the live DOM, and the
// model echoes tenant data (SQL rows, RAG documents, tool results) where an
// <img onerror> or javascript: link could be planted. Parses into an inert
// document, drops executable elements, event-handler attributes and
// script-bearing URLs, and returns the surviving markup.
function sanitizeHtmlFragment(html) {
    const source = String(html || '');
    if (!source) return '';
    if (typeof DOMParser === 'undefined') {
        return $('<div>').text(source).html();
    }

    const BLOCKED_TAGS = new Set([
        'script', 'style', 'iframe', 'frame', 'frameset', 'object', 'embed', 'applet',
        'link', 'meta', 'base', 'form', 'input', 'button', 'textarea', 'select', 'option',
        'svg', 'math', 'template', 'noscript',
    ]);
    const URL_ATTRS = new Set(['href', 'src', 'xlink:href', 'action', 'formaction', 'srcset', 'poster', 'background', 'data']);

    const isUnsafeUrl = (value, attrName, tagName) => {
        // Strip whitespace/control chars browsers ignore ("java\tscript:").
        const normalized = String(value || '').replace(/[\u0000-\u0020\u007f-\u00a0]/g, '').toLowerCase();
        if (normalized.startsWith('javascript:') || normalized.startsWith('vbscript:')) return true;
        if (normalized.startsWith('data:')) {
            return !(tagName === 'img' && attrName === 'src' && normalized.startsWith('data:image/'));
        }
        return false;
    };

    const doc = new DOMParser().parseFromString(source, 'text/html');
    const walk = (node) => {
        Array.from(node.children).forEach((el) => {
            const tag = el.tagName.toLowerCase();
            if (BLOCKED_TAGS.has(tag)) {
                el.remove();
                return;
            }
            Array.from(el.attributes).forEach((attr) => {
                const name = attr.name.toLowerCase();
                if (name.startsWith('on') || name === 'style' || name === 'srcdoc') {
                    el.removeAttribute(attr.name);
                    return;
                }
                if (URL_ATTRS.has(name) && isUnsafeUrl(attr.value, name, tag)) {
                    el.removeAttribute(attr.name);
                }
            });
            if (tag === 'a') {
                // A link in an answer never replaces the chat: following it in
                // the same tab loses the conversation on screen (e.g. the link to
                // connect an external MCP account).
                el.setAttribute('target', '_blank');
                el.setAttribute('rel', 'noopener noreferrer');
            }
            walk(el);
        });
    };
    walk(doc.body);
    return doc.body.innerHTML;
}

$(document).ready(function () {
    // Si viene un Token retornado por login con APY-KEY se gatilla el redeem a una sesion de flask
        if (window.redeemToken) {
            const url = '/api/redeem_token';
            // No await: dejamos que callToolkit maneje todo internamente
            callToolkit(url, {'token': window.redeemToken}, "POST").catch(() => {});
        }

    const layoutContainer = document.querySelector('.chat-layout-container');
    const promptAssistantCollapse = document.getElementById('prompt-assistant-collapse');

    if (layoutContainer && promptAssistantCollapse) {
        promptAssistantCollapse.addEventListener('show.bs.collapse', function () {
            layoutContainer.classList.add('prompt-assistant-open');
            setTimeout(() => {
                window.scrollTo({ top: document.body.scrollHeight, behavior: 'smooth' });
            }, 300);
        });

        promptAssistantCollapse.addEventListener('hide.bs.collapse', function () {
            layoutContainer.classList.remove('prompt-assistant-open');
        });
    }

    // --- chat main event hadlers ---
    $('#send-button').on('click', handleChatMessage);
    $('#stop-button').on('click', abortCurrentRequest);
    if (window.sendButtonColor)
        $('#send-button i').css('color', window.sendButtonColor);


    // The welcome of an empty chat: a question is asked with one click.
    $('#chat-container').on('click', '.chat-welcome-question', function () {
        if (isRequestInProgress) return;
        $('#question').val(this.dataset.question).trigger('input');
        handleChatMessage();
    }).on('click', '.chat-welcome-more', () => $('#open-help-button').trigger('click'));

    // Handles Enter key press to send a message
    const questionTextarea = $('#question');
    questionTextarea.data('placeholder', questionTextarea.attr('placeholder'));
    questionTextarea.on('keypress', function (event) {
        if (event.key === 'Enter' && !event.shiftKey) {
            event.preventDefault();
            handleChatMessage();
        }
    });

    // Handles auto-resizing and enables the send button on input
    questionTextarea.on('input', function () {
        autoResizeTextarea(this);
        updateSendButtonState();
    });

    // Set the initial disabled state of the send button
    updateSendButtonState();

});

/**
 * Main function to handle sending a chat message.
 */
const handleChatMessage = async function () {
    if (isRequestInProgress || $('#send-button').hasClass('disabled')) {
        return;
    }

    isRequestInProgress = true;
    toggleSendStopButtons(true);
    let liveTurn = null;
    let turnActivity = null;

    try {
        const question = $('#question').val().trim();
        const agent = selectedPrompt;
        const displayMessage = agent ? (agent.description || agent.prompt) : question;
        const clientData = {};

        if (agent) {
            (agent.custom_fields || []).forEach(field => {
                const value = agentFieldValue(field);
                if (value) {
                    clientData[field.data_key] = value;
                }
            });
        }

        if (!displayMessage) {
            return;
        }

        const files = window.filePond.getFiles();
        $('.chat-welcome').remove();

        if (agent) {
            displayAgentRun({
                name: displayMessage,
                params: agentRunParams(agent.custom_fields, clientData),
                instruction: question,
                files: files,
            });
        } else {
            displayUserMessage(question, true, question, files);
        }
        // A live turn shows its activity ("Pensando…" and the seconds) from the
        // moment the question leaves, not after the first event: no spinner
        // first and activity after. The spinner stays for a turn that cannot
        // stream (the company turned it off, an old browser).
        const chatStream = window.IATChatStream;
        const streaming = !!(chatStream && chatStream.shouldStream(window.currentLlmModel || window.defaultLlmModel || ''));
        if (streaming) {
            liveTurn = chatStream.createLiveTurn();
            liveTurn.start();
        } else {
            showSpinner();
        }
        resetAllInputs();

        const filesBase64 = await Promise.all(files.map(fileItem => toBase64(fileItem.file)));
        // The files now travel with the question (and show in it): the input bar is free for the next one.
        if (window.filePond && files.length) {
            window.filePond.removeFiles();
        }

        // The conversation this turn belongs to (BL-001): created before its
        // first turn, so a turn that is stopped or fails is kept in it too.
        const conversationId = window.IATConversations
            ? await window.IATConversations.ensureConversation(displayMessage)
            : null;

        const data = {
            question: agent ? '' : question,
            prompt_name: agent ? agent.prompt : null,
            instruction: agent ? question : '',
            client_data: clientData,
            files: filesBase64.map(f => ({ filename: f.name, content: f.base64 })),
            user_identifier: window.user_identifier,
            model: (window.currentLlmModel || window.defaultLlmModel || ''),
            reasoning_effort: (window.currentLlmReasoningEffort || '')
        };
        if (conversationId) {
            data.conversation_id = conversationId;
        }

        let responseData = undefined;
        if (streaming && liveTurn) {
            // Live turn (BL-023): progress while it runs, then the same final JSON.
            abortController = new AbortController();
            const turn = liveTurn;
            responseData = await chatStream.run({
                apiPath: "/api/llm_query/stream",
                data: data,
                signal: abortController.signal,
                handlers: { onEvent: (event, payload) => handleChatStreamEvent(event, payload, turn) },
            });
            if (responseData === chatStream.FALLBACK) {
                // The server does not stream this turn: a plain request, with the spinner.
                responseData = undefined;
                liveTurn.remove();
                showSpinner();
            } else {
                // The final answer replaces the live one; the turn's activity
                // stays above it, collapsed.
                turnActivity = liveTurn.finish(responseData && responseData.reasoning_content);
            }
            liveTurn = null;
        }
        if (responseData === undefined) {
            responseData = await callToolkit("/api/llm_query", data, "POST");
        }

        // Delegamos el procesamiento de la respuesta a la nueva función
        processBotResponse(responseData, { activity: turnActivity });
        if (window.IATConversations) {
            window.IATConversations.afterTurn(responseData);
        }

    } catch (error) {
        if (liveTurn) {
            liveTurn.markIncomplete(error.name === 'AbortError');
        }
        if (error.name === 'ChatStreamError' || error.name === 'ChatStreamInterrupted') {
            const errorIcon = $('<i>').addClass('bi bi-exclamation-triangle');
            const errorText = $('<p>').text(error.message);
            displayBotMessage($('<div>').addClass('error-section').append(errorIcon).append(errorText));
        } else if (error.name === 'AbortError') {
            const icon = $('<i>').addClass('bi bi-stop-circle me-2');
            const textSpan = $('<span>').text('La generación de la respuesta ha sido detenida.');
            const abortMessage = $('<div>').addClass('system-message').append(icon).append(textSpan);
            displayBotMessage(abortMessage);
        } else {
            console.error("Error in handleChatMessage:", error);
            const errorSection = $('<div>').addClass('error-section').append('<p>Ocurrió un error al procesar la solicitud.</p>');
            displayBotMessage(errorSection);
        }
    } finally {
        isRequestInProgress = false;
        hideSpinner();
        toggleSendStopButtons(false);
        updateSendButtonState();
        if (window.filePond) {
            window.filePond.removeFiles();
        }
    }
};

/**
 * Processes the response data from the LLM and displays it in the chat.
 * Handles multimodal content: uses 'answer' for text (HTML) and 'content_parts' for images.
 * @param {object} responseData - The JSON response from the server.
 */
function processBotResponse(responseData, options = {}) {
    if (!responseData || (!responseData.answer && !responseData.content_parts)) {
        return;
    }

    const botMessageContainer = $('<div>').addClass('bot-message-container');

    // 1. A live turn keeps its activity (reasoning, tools) above the answer
    //    (BL-023); otherwise the reasoning goes in the collapsible block.
    if (options.activity) {
        botMessageContainer.append(options.activity);
    } else if (responseData.reasoning_content) {
        const uniqueId = 'reasoning-' + Date.now();
        const reasoningBlock = $(`
                <div class="reasoning-block">
                    <button class="reasoning-toggle btn btn-sm btn-link text-decoration-none p-0"
                        type="button" data-bs-toggle="collapse" data-bs-target="#${uniqueId}"
                        aria-expanded="false" aria-controls="${uniqueId}">
                        <i class="bi bi-lightbulb me-1"></i> ${t_js('show_reasoning')}
                    </button>
                    <div class="collapse mt-2" id="${uniqueId}">
                        <div class="reasoning-card"></div>
                    </div>
                </div>
            `);
        // The reasoning echoes tenant data (SQL rows, documents, tool results):
        // it goes in as text, never parsed as HTML.
        reasoningBlock.find('.reasoning-card').text(responseData.reasoning_content);
        botMessageContainer.append(reasoningBlock);
    }

    // 2. Agregar la respuesta final
    const answerSection = $('<div>').addClass('answer-section llm-output');

    // A. Texto: Usamos 'answer' porque contiene el HTML procesado y limpio del backend.
    // Evitamos usar content_parts[type=text] porque contiene el JSON crudo del LLM.
    if (responseData.answer) {
        answerSection.append(sanitizeHtmlFragment(responseData.answer));
    }

    // B. Imágenes: Iteramos content_parts buscando SOLO imágenes para adjuntarlas.
    if (responseData.content_parts && responseData.content_parts.length > 0) {
        responseData.content_parts.forEach(part => {
            if (part.type === 'image' && part.source && part.source.url) {
                const imgContainer = $('<div>').addClass('image-part my-3 text-center');
                const img = $('<img>')
                    .attr('src', part.source.url)
                    .addClass('img-fluid rounded shadow-sm border')
                    .css({'max-height': '400px', 'cursor': 'pointer'})
                    .on('click', () => window.open(part.source.url, '_blank'));

                imgContainer.append(img);
                answerSection.append(imgContainer);
            }
        });
    }

    botMessageContainer.append(answerSection);
    botMessageContainer.append(answerActions(responseData, answerSection));

    // 3. Mostrar el contenedor completo
    displayBotMessage(botMessageContainer);

    // 4. Charts and other parts (BL-025) fill their slots once the answer is on
    //    the page, where they have a width to draw in.
    if (window.IATCharts) {
        const hasParts = Array.isArray(responseData.parts) && responseData.parts.length;
        Promise.all([
            hasParts ? window.IATCharts.renderParts(answerSection, responseData.parts) : null,
            window.IATCharts.renderDiagrams(answerSection),
        ]).then(() => {
            const chatContainer = $('#chat-container');
            chatContainer.scrollTop(chatContainer[0].scrollHeight);
        });
    }
}

/** The answer as plain text: what is copied, and what a proposal starts from. */
function answerPlainText(answerSection) {
    const clone = $(answerSection).clone();
    clone.find('.iat-chart-controls, .iat-chart-sql, .iat-chart-note, .answer-actions, .memory-proposal').remove();
    // A table reads one row per line, its cells apart: "Produce | 8".
    clone.find('table').each(function () {
        const rows = $(this).find('tr').map(function () {
            return $(this).find('th, td').map(function () {
                return $(this).text().replace(/\s+/g, ' ').trim();
            }).get().join(' | ');
        }).get();
        $(this).replaceWith(document.createTextNode('\n' + rows.join('\n') + '\n'));
    });
    clone.find('p, li, h1, h2, h3, h4, h5, h6, pre, blockquote').append('\n');
    return clone.text()
        .split('\n').map(line => line.replace(/[ \t]+/g, ' ').trim()).join('\n')
        .replace(/\n{3,}/g, '\n\n').trim();
}

/**
 * Actions under an answer (BL-001): copy it, or propose it to the company's
 * memory. A proposal is shared with everyone, so it goes through a short step
 * where the person keeps only what is worth remembering (a criterion, a
 * definition), not the figures of the moment.
 */
function answerActions(responseData, answerSection) {
    const bar = $('<div>').addClass('answer-actions');
    const button = (icon, label) => $('<button type="button">').addClass('answer-action')
        .attr({ title: label, 'aria-label': label })
        .append($('<i>').addClass(`bi ${icon}`).attr('aria-hidden', 'true'), $('<span>').text(label));

    const copy = button('bi-copy', t_js('answer_copy'));
    copy.on('click', async () => {
        try {
            await navigator.clipboard.writeText(answerPlainText(answerSection));
            copy.find('span').text(t_js('answer_copied'));
            copy.find('i').attr('class', 'bi bi-check2');
            setTimeout(() => {
                copy.find('span').text(t_js('answer_copy'));
                copy.find('i').attr('class', 'bi bi-copy');
            }, 1800);
        } catch (e) {
            toastr.error(t_js('answer_copy_error'));
        }
    });
    bar.append(copy);

    if (typeof window.saveItemToMemory === 'function') {
        const propose = button('bi-journal-plus', t_js('memory_propose'));
        propose.on('click', () => openMemoryProposal(responseData, answerSection, bar));
        bar.append(propose);
    }

    // What the answer did to get there, when the company turned it on.
    const receipt = window.IATExecutionReceipt ? window.IATExecutionReceipt.button(responseData) : null;
    if (receipt) {
        bar.append(receipt);
    }
    return bar;
}

function openMemoryProposal(responseData, answerSection, bar) {
    if (bar.next('.memory-proposal').length) {
        bar.next('.memory-proposal').find('textarea').trigger('focus');
        return;
    }
    const panel = $('<div>').addClass('memory-proposal');
    panel.append($('<div>').addClass('memory-proposal-title').text(t_js('memory_propose_title')));
    panel.append($('<div>').addClass('memory-proposal-note').text(t_js('memory_propose_note')));
    const text = $('<textarea>').addClass('form-control form-control-sm').attr('rows', 6)
        .val(answerPlainText(answerSection).slice(0, 4000));
    panel.append(text);
    const actions = $('<div>').addClass('memory-proposal-actions');
    const cancel = $('<button type="button">').addClass('btn btn-sm btn-outline-secondary').text(t_js('memory_propose_cancel'));
    const send = $('<button type="button">').addClass('btn btn-sm btn-branded-primary').text(t_js('memory_propose_send'));
    actions.append(cancel, send);
    panel.append(actions);
    bar.after(panel);
    text.trigger('focus');

    cancel.on('click', () => panel.remove());
    send.on('click', async () => {
        const content = String(text.val() || '').trim();
        if (!content) {
            text.trigger('focus');
            return;
        }
        send.prop('disabled', true);
        const sourceMeta = { origin: 'chat_answer' };
        // Where it came from (BL-001): its conversation and message.
        const conversationId = window.IATConversations ? window.IATConversations.currentId() : null;
        if (conversationId) sourceMeta.conversation_id = conversationId;
        if (responseData && responseData.assistant_message_id) sourceMeta.message_id = responseData.assistant_message_id;
        const saved = await window.saveItemToMemory({
            item_type: 'chat_assistant_message',
            content_text: content,
            title: content.split('\n')[0].slice(0, 120),
            source_meta: sourceMeta,
        }, { silentSuccess: true });
        if (saved) {
            panel.remove();
            toastr.success(t_js('memory_proposed'));
        } else {
            send.prop('disabled', false);
        }
    });
}


/**
 * Resets all inputs to their initial state.
 */
function resetAllInputs() {
    resetPromptSelection();
    $('#question').val('');
    autoResizeTextarea($('#question')[0]);

    const promptCollapseEl = document.getElementById('prompt-assistant-collapse');
    const promptCollapse = bootstrap.Collapse.getInstance(promptCollapseEl);
    if (promptCollapse) {
        promptCollapse.hide();
    }

    updateSendButtonState();
}

/**
 * Enables or disables the send button: a question needs text, and an agent its
 * required fields. The agent's own button follows, and says what is missing.
 */
function updateSendButtonState() {
    const missing = missingAgentFields();
    const ready = selectedPrompt ? missing.length === 0 : !!$('#question').val().trim();
    $('#send-button').toggleClass('disabled', !ready);

    if (selectedPrompt) {
        $('#run-agent-button').prop('disabled', !ready || isRequestInProgress);
        $('#run-agent-hint').toggleClass('is-missing', missing.length > 0).text(missing.length
            ? t_js('agent_missing_fields').replace('{fields}', missing.map(field => field.label || field.data_key).join(', '))
            : t_js('agent_run_hint'));
    }
}

/**
 * Auto-resizes the textarea to fit its content.
 */
function autoResizeTextarea(element) {
    element.style.height = 'auto';
    element.style.height = (element.scrollHeight) + 'px';
}

/**
 * Toggles the main action button between 'Send' and 'Stop'.
 * @param {boolean} showStop - If true, shows the Stop button. Otherwise, shows the Send button.
 */
const toggleSendStopButtons = function (showStop) {
    $('#send-button-container').toggle(!showStop);
    $('#stop-button-container').toggle(showStop);
};

/**
 * Generic function to make API calls to the backend.
 * @param {string} apiPath - The API endpoint path.
 * @param {object} data - The data payload to send.
 * @param {string} method - The HTTP method (e.g., 'POST').
 * @param {number} timeoutMs - Timeout in milliseconds.
 * @returns {Promise<object|null>} The response data or null on error.
 */
const callToolkit = async function(apiPath, data, method, timeoutMs = 500000) {
    // normalize the url for avoiding double //
    const base = (window.iatoolkit_base_url || '').replace(/\/+$/, '');
    const company = (window.companyShortName || '').replace(/^\/+|\/+$/g, '');
    const path = apiPath.startsWith('/') ? apiPath : `/${apiPath}`;
    const url = `${base}/${company}${path}`;


    abortController = new AbortController();
    const timeoutId = setTimeout(() => abortController.abort(), timeoutMs);

    try {
        const fetchOptions = {
                method: method,
                signal: abortController.signal,
                credentials: 'include'
            };

        // Solo agrega body si el método lo soporta y hay datos
        const methodUpper = (method || '').toUpperCase();
        const canHaveBody = !['GET', 'HEAD'].includes(methodUpper);
        if (canHaveBody && data !== undefined && data !== null) {
            fetchOptions.body = JSON.stringify(data);
            fetchOptions.headers = {"Content-Type": "application/json"};

        }
        const response = await fetch(url, fetchOptions);
        clearTimeout(timeoutId);

        // answer is NOT OK (status != 200)
        if (!response.ok) {
            if (response.status === 401) {
                const homeUrl = `${base}/${company}/home?session_expired=1`;
                window.location.assign(homeUrl);
                return null;
            }

            try {
                // Intentamos leer el error como JSON, que es el formato esperado de nuestra API.
                const errorData = await response.json();

                // if it's a iatoolkit error  (409 o 400 with a message), shot it on the chat
                if (errorData && (errorData.error_message || errorData.error)) {
                    const errorMessage = errorData.error_message || errorData.error || t_js('unknown_server_error');
                    const errorIcon = '<i class="bi bi-exclamation-triangle"></i>';
                    const endpointError = $('<div>').addClass('error-section').html(errorIcon + `<p>${errorMessage}</p>`);
                    displayBotMessage(endpointError);
                } else {
                    // if there is not message, we show a generic error message
                    throw new Error(`Server error: ${response.status}`);
                }
            } catch (e) {
                // Si response.json() falla, es porque el cuerpo no era JSON (ej. un 502 con HTML).
                // Mostramos un error genérico y más claro para el usuario.
                const errorMessage = `Error de comunicación con el servidor (${response.status}). Por favor, intente de nuevo más tarde.`;
                toastr.error(errorMessage);
            }

            // stop the flow on the calling function
            return null;
        }

        // if the answer is OK
        return await response.json();
    } catch (error) {
        clearTimeout(timeoutId);
        if (error.name === 'AbortError') {
            throw error; // Re-throw to be handled by handleChatMessage
        } else {
            toastr.error(t_js('network_error') );
        }
        return null;
    }
};


/** Previews of the files of a message: images as thumbnails, the rest by name. */
function messageAttachments(files) {
    const container = $('<div>').addClass('mt-2 d-flex flex-wrap gap-2');
    files.forEach(fileItem => {
        const file = fileItem.file;
        if (file.type && file.type.startsWith('image/')) {
            const imgUrl = URL.createObjectURL(file);
            container.append($('<img>')
                .attr('src', imgUrl)
                .addClass('rounded border')
                .css({ 'max-height': '80px', 'max-width': '120px', 'object-fit': 'cover', 'cursor': 'pointer' })
                .on('click', () => window.open(imgUrl, '_blank'))); // Click para ver en grande
        } else {
            container.append($('<span>').addClass('badge bg-light text-dark border p-2 text-wrap')
                .append($('<i>').addClass('bi bi-file-earmark-text me-1'), document.createTextNode(` ${file.name}`)));
        }
    });
    return container;
}

/**
 * Displays the user's message in the chat container.
 * @param {string} message - The full message string to display.
 * @param {boolean} isEditable - Determines if the edit icon should be shown.
 * @param {string} originalQuestion - The original text to put back in the textarea for editing.
 * @param {Array} [files] - Optional array of FilePond file items.
 */
const displayUserMessage = function(message, isEditable, originalQuestion, files = []) {
    const chatContainer = $('#chat-container');
    const userMessage = $('<div>').addClass('message shadow-sm');
    const messageText = $('<span>').text(message);
    const actionsBar = $('<div>').addClass('message-actions');

    userMessage.append(messageText);

    if (files && files.length > 0) {
        userMessage.append(messageAttachments(files).addClass('ms-3'));
    }

    if (isEditable) {
        const editIcon = $('<i>').addClass('p-2 bi bi-pencil-fill edit-icon edit-pencil').attr('title', 'Edit query').on('click', function () {
            // It goes back to the chat, not to an agent chosen meanwhile.
            if (selectedPrompt) resetPromptSelection();
            $('#question').val(originalQuestion)
            autoResizeTextarea($('#question')[0]);
            $('#send-button').removeClass('disabled');

            if (window.innerWidth > 768)
                $('#question').focus();
        });
        actionsBar.append(editIcon);
    }

    // A question is not company knowledge: nothing to propose to the memory here.
    userMessage.append(actionsBar);
    chatContainer.append(userMessage);
    chatContainer.scrollTop(chatContainer[0].scrollHeight);
};

/**
 * Appends a message from the bot to the chat container.
 * @param {jQuery} section - The jQuery object to append.
 */
function displayBotMessage(section) {
    const chatContainer = $('#chat-container');
    chatContainer.append(section);
    chatContainer.scrollTop(chatContainer[0].scrollHeight);
}

/**
 * Aborts the current in-progress API request.
 */
const abortCurrentRequest = function () {
    if (isRequestInProgress && abortController) {
        abortController.abort();
    }
};

/**
 * Shows the loading spinner in the chat.
 */
const showSpinner = function () {
    if ($('#spinner').length) return;
    const accessibilityClass = (typeof bootstrap !== 'undefined') ? 'visually-hidden' : 'sr-only';
    const spinnerText = t_js('loading');
    const spinner = $(`
        <div id="spinner" style="display: flex; align-items: center; justify-content: start; margin: 10px 0; padding: 10px;">
            <div class="spinner-border" role="status" style="width: 1.5rem; height: 1.5rem; margin-right: 15px;">
                <span class="${accessibilityClass}">Loading...</span>
            </div>
            <span id="spinner-text" style="font-weight: bold; font-size: 15px;">${spinnerText}</span>
        </div>
    `);
    $('#chat-container').append(spinner).scrollTop($('#chat-container')[0].scrollHeight);
};

/**
 * Progress of a live turn (BL-023): every event but `final` and `error`.
 */
function handleChatStreamEvent(event, payload, liveTurn) {
    if (!liveTurn) return;
    if (event === 'round_start') {
        liveTurn.roundStart(payload.round);
    } else if (event === 'tool_start') {
        liveTurn.toolStart(payload.call_id, payload.name);
    } else if (event === 'tool_end') {
        liveTurn.toolEnd(payload.call_id, payload.ok === true, payload.ms);
    } else if (event === 'reasoning_delta') {
        liveTurn.appendReasoning(payload.text);
    } else if (event === 'text_delta') {
        liveTurn.appendText(payload.text);
    } else if (event === 'round_end') {
        liveTurn.endRound(payload.has_tool_calls === true);
    }
}

/**
 * Hides the loading spinner.
 */
function hideSpinner() {
    $('#spinner').fadeOut(function () {
        $(this).remove();
    });
}

/**
 * Converts a File object to a Base64 encoded string.
 * @param {File} file The file to convert.
 * @returns {Promise<{name: string, base64: string}>}
 */
function toBase64(file) {
    return new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve({name: file.name, base64: reader.result.split(",")[1]});
        reader.onerror = reject;
        reader.readAsDataURL(file);
    });
}
