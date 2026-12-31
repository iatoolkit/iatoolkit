$(document).ready(function () {
// --- PROMPT ASSISTANT FUNCTIONALITY ---
    const $promptCollapse = $('#prompt-assistant-collapse');

    if ($promptCollapse.length) {
        $promptCollapse.on('shown.bs.collapse', function () {
            // Scroll to bottom smoothly when the collapse is shown
            $('html, body').animate(
                { scrollTop: $(document).height() },
                'slow'
            );
        });
    }

    $('.input-area').on('click', '.dropdown-menu a.dropdown-item', function (event) {
        event.preventDefault();
        const promptData = $(this).data();

        const promptObject = {
            prompt: promptData.promptName,
            description: promptData.promptDescription,
            agent_type: promptData.agentType,
            custom_fields: typeof promptData.customFields === 'string' ? JSON.parse(promptData.customFields) : promptData.customFields
        };
        selectPrompt(promptObject);
    });

    $('#clear-selection-button').on('click', removeSelectedAgent);
    $('#run-agent-button').on('click', handleChatMessage);

    $('#selected-agent')
        .on('input change', '.agent-field input', updateSendButtonState)
        .on('keydown', function (event) {
            if (event.key === 'Escape') {
                event.preventDefault();
                removeSelectedAgent();
            } else if (event.key === 'Enter' && $(event.target).is('input') && !event.originalEvent.isComposing) {
                event.preventDefault();
                handleChatMessage();
            }
        });
});

/**
 * Handles the selection of an agent from the dropdown: it is one click (or
 * Enter) away from running, unless it has fields to fill in first.
 * @param {object} prompt The prompt object read from data attributes.
 */
function selectPrompt(prompt) {
    selectedPrompt = prompt;
    const fields = prompt.custom_fields || [];

    $('#selected-agent-name').text(prompt.description || prompt.prompt);
    $('#agent-picker').prop('hidden', true);
    $('#selected-agent').prop('hidden', false).toggleClass('has-fields', fields.length > 0);
    renderDynamicInputs(fields);

    // What is typed goes along as an instruction. A decision agent reads only its fields.
    const takesInstruction = prompt.agent_type !== 'decision';
    const question = $('#question');
    if (!takesInstruction) {
        question.val('');
        autoResizeTextarea(question[0]);
    }
    // The long text does not fit on a phone.
    const invitation = window.innerWidth > 768 ? 'agent_instruction_placeholder' : 'agent_instruction_placeholder_short';
    question.prop('disabled', !takesInstruction)
        .attr('placeholder', t_js(takesInstruction ? invitation : 'agent_no_instruction'));

    updateSendButtonState();
    if (!fields.length) {
        $('#run-agent-button').trigger('focus');
    } else if (window.innerWidth > 768) {
        // On a phone it would open the keyboard over the fields.
        $('#dynamic-inputs-container input').first().trigger('focus');
    }
}

/** The person changed their mind: back to choosing, keeping what they typed. */
function removeSelectedAgent() {
    resetPromptSelection();
    updateSendButtonState();
    $('#prompt-select-button').trigger('focus');
}

/**
 * Resets the prompt selection and clears associated UI elements.
 */
function resetPromptSelection() {
    selectedPrompt = null;
    $('#selected-agent').prop('hidden', true);
    $('#agent-picker').prop('hidden', false);
    $('#dynamic-inputs-container').empty();
    const question = $('#question');
    question.prop('disabled', false).attr('placeholder', question.data('placeholder'));
}

/** The value given to a field of the selected agent. */
function agentFieldValue(field) {
    const input = document.getElementById(`${field.data_key}-id`);
    return input ? input.value.trim() : '';
}

/** The required fields of the selected agent that are still empty. */
function missingAgentFields() {
    return ((selectedPrompt && selectedPrompt.custom_fields) || [])
        .filter(field => field.required && !agentFieldValue(field));
}

/**
 * Renders the input fields of the selected agent.
 * @param {Array<object>} fields The array of custom field configurations.
 */
function renderDynamicInputs(fields) {
    const container = $('#dynamic-inputs-container').empty();
    // Which ones are optional is only worth saying when some are not.
    const someRequired = fields.some(field => field.required);

    fields.forEach(field => {
        const id = `${field.data_key}-id`;
        const label = $('<label>').attr('for', id).text(field.label || field.data_key);
        if (someRequired && !field.required) {
            label.append(' ', $('<span>').text(t_js('agent_field_optional')));
        }
        const input = $('<input>').addClass('form-control')
            .attr({ type: field.type || 'text', id: id }).prop('required', !!field.required);
        container.append($('<div>').addClass('agent-field').append(label, input));
    });
}

/** The agent of a saved turn, as the menu has it now; undefined when it is no longer there. */
function findAgent(promptName) {
    const groups = Array.isArray(window.availablePrompts) ? window.availablePrompts : [];
    for (const group of groups) {
        const agent = (group.prompts || []).find(item => item.prompt === promptName);
        if (agent) return agent;
    }
    return undefined;
}

/** What the card shows of the agent's fields: the ones with a value, by their label. */
function agentRunParams(fields, values) {
    return (fields || [])
        .filter(field => values && values[field.data_key])
        .map(field => {
            const value = String(values[field.data_key]);
            const date = field.type === 'date' && /^(\d{4})-(\d{2})-(\d{2})$/.exec(value);
            return {
                label: field.label || field.data_key,
                value: date ? new Date(+date[1], date[2] - 1, +date[3]).toLocaleDateString() : value,
            };
        });
}

/** An agent that was run, drawn as a card so it does not read as a written message. */
function displayAgentRun({ name, params = [], instruction = '', files = [] }) {
    const heading = $('<div>').addClass('agent-heading').append(
        $('<div>').addClass('agent-label').text(t_js('agent_run')),
        $('<div>').addClass('agent-name').text(name));
    if (params.length) {
        heading.append($('<div>').addClass('agent-run-params').append(params.map(param =>
            $('<div>').append($('<span>').text(`${param.label}: `), document.createTextNode(param.value)))));
    }
    if (files.length) {
        heading.append(messageAttachments(files));
    }
    const card = $('<div>').addClass('agent-run').append(
        $('<div>').addClass('agent-run-main').append(
            $('<span>').addClass('agent-icon').append($('<i>').addClass('bi bi-magic').attr('aria-hidden', 'true')),
            heading));
    if (instruction) {
        card.append($('<div>').addClass('agent-run-instruction').append(
            $('<span>').text(t_js('agent_instruction')), document.createTextNode(instruction)));
    }
    displayBotMessage(card);
}

/** The same card for a turn read back from its conversation. */
function displaySavedAgentRun(message, files) {
    const agent = findAgent(message.prompt_name);
    displayAgentRun({
        name: (agent && agent.description) || message.prompt_name.replace(/_/g, ' '),
        params: agentRunParams(agent && agent.custom_fields, message.prompt_params),
        // Without an instruction the turn was saved with the agent's name.
        instruction: message.content === message.prompt_name ? '' : (message.content || ''),
        files: files,
    });
}
