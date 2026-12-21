// Explicitly loaded by Ralph, never discovered as a project-wide extension.
import { spawnSync } from 'node:child_process';

const name = 'factory_submit';

export default function factorySubmit(pi) {
  pi.registerFlag('factory-contract', { type: 'string', description: 'Ralph final-answer schema' });
  pi.on('session_start', () => {
    const { contract, schema, attempts } = JSON.parse(pi.getFlag('factory-contract'));
    let remaining = attempts;
    let terminal = false;
    let answer;
    let previous;
    let fields;

    // No shell, user-selected command, files, agent history or network. Check the
    // original arguments before Pi's type coercion or removal of unknown fields.
    function check(text) {
      const run = spawnSync('python3', ['-I', '-B', '-S', '.factory/loop/protocol.py'], {
        input: JSON.stringify({ contract, answer: text, previous }), encoding: 'utf8', timeout: 5000,
      });
      if (run.status !== 0) return { status: 'unavailable' };
      return JSON.parse(run.stdout);
    }

    const tool = {
      name, label: 'Submit decision', exposure: 'model-only', executionMode: 'sequential',
      description: 'Submit the complete final decision as the only call in your last turn. '
        + 'Correct rejected fields without discarding findings or repeating the investigation.',
      parameters: schema,
      constrainedSampling: { type: 'json_schema', strict: 'prefer' },
      prepareArguments(args) {
        if (terminal || remaining < 1) throw new Error('Submission closed');
        answer = JSON.stringify(args);
        const result = check(answer);
        if (result.status === 'retry') {
          previous = answer;
          fields = result.fields;
          const prompt = fields ? patchPrompt : 'Call factory_submit again. Change only invalid fields; keep findings in order.';
          throw new Error(`${result.error}. ${prompt}`);
        }
        if (result.status !== 'accepted') {
          terminal = true;
          throw new Error('Incomplete review or validator unavailable');
        }
        return args;
      },
      async execute() {
        terminal = true;
        return { content: [{ type: 'text', text: 'Submitted.' }], details: { answer }, terminate: true };
      },
    };
    const patchPrompt = 'Call factory_submit with ONLY the requested keys in the updated schema. '
      + 'Finding numbers start at 1. The original report is retained; do not resend it.';
    pi.registerTool(tool);

    function correctionOnly() {
      if (fields) {
        const definitions = { ...schema.properties.findings.items.properties, complete: schema.properties.complete };
        const properties = Object.fromEntries(Object.entries(fields).map(([slot, key]) => [slot, definitions[key]]));
        pi.registerTool({ ...tool, description: patchPrompt, parameters: {
          type: 'object', properties, required: Object.keys(properties), additionalProperties: false,
        } });
      }
      pi.setActiveTools([name]);
    }
    // The judge and planner have only this non-operational channel.
    // Specialists keep their normal review tools.
    pi.setActiveTools(contract.kind === 'audit' ? [...new Set([...pi.getActiveTools(), name])] : [name]);

    pi.on('turn_end', (event, ctx) => {
      const { message, toolResults } = event;
      const submitted = toolResults.filter(r => r.toolName === name);
      const calls = message.content.filter(c => c.type === 'toolCall' && c.name === name);
      if (calls.length !== submitted.length || (calls.length && calls[0].id !== submitted[0].toolCallId)) {
        return ctx.abort();
      }
      if (submitted.length === 1 && toolResults.length === 1 && !submitted[0].isError) return;
      if (submitted.length && toolResults.length !== 1) return ctx.abort();
      if (!submitted.length && toolResults.length) {
        if (contract.kind !== 'audit' || remaining !== attempts) ctx.abort();
        return; // Ordinary investigation, never during correction.
      }
      if (['error', 'aborted'].includes(message.stopReason)) return;
      if (terminal || --remaining <= 0) return ctx.abort();
      if (submitted.length) return correctionOnly(); // Pi delivers the validation error.
      // A text-only answer is never a verdict. Keep this exact in-memory review.
      const text = message.content.filter(c => c.type === 'text').map(c => c.text).join('');
      const result = contract.kind === 'audit' ? check(text) : undefined;
      if (result && !['accepted', 'retry'].includes(result.status)) return ctx.abort();
      previous = text;
      fields = result?.fields;
      correctionOnly();
      return { continue: true, entries: [...event.entries, {
        type: 'custom_message', customType: 'factory-submission-required', display: false,
        content: fields ? `${result.error}. ${patchPrompt}`
          : 'Use factory_submit now, not assistant text. Submit the same decision and every finding.',
      }] };
    });
  });
}
