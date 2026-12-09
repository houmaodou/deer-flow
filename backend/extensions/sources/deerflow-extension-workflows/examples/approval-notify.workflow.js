// Approval checkpoint that pushes WeChat before it blocks on a human.
// Paste this function body into the Script workflows page (no imports required).
// Requires the deployment tool `notify_wechat` to have a webhook configured;
// without it the push step degrades to a logged no-op and the checkpoint still waits.
const title = args.title || 'workflow review';
const runsUrl = args.runsUrl || '/workspace/extensions/community.workflows/runs';
const agentRef = args.agentRef || 'lead_agent';

const evidence = await agent({
  stepId: 'evidence',
  agentRef: agentRef,
  task: {
    instruction: 'Identify applicable requirements and cite source evidence. Return JSON.',
    product: args.product
  }
});

// Tell the human now, while the output is still unapproved. This step can only
// send text: the destination address is fixed by the deployment, never by us.
let notify;
try {
  const summary = String(evidence.output).replace(/\s+/g, ' ').slice(0, 400);
  notify = await agent({
    stepId: 'notify',
    agentRef: agentRef,
    task: {
      instruction:
        'Call the notify_wechat tool exactly once, then reply DONE. ' +
        'Do not call any other tool and do not summarise the tool result.',
      text:
        '\u5de5\u4f5c\u6d41\u300c' + title + '\u300d\u5df2\u5230\u5f85\u5ba1\u6279\u70b9\u3002\n' +
        '\u8bf7\u6253\u5f00 ' + runsUrl + ' \u627e\u5230\u6807\u9898\u4e3a\u300c' + title + '\u300d\u7684\u8fd0\u884c\uff0c' +
        '\u70b9\u300cApprove this version\u300d\u6216\u300cReject this version\u300d\u3002\n' +
        '\u5f85\u6279\u5185\u5bb9\u6458\u8981\uff1a' + summary
    }
  });
  log('WeChat push dispatched for the pending checkpoint.');
} catch (error) {
  notify = {output: {error: String(error)}};
  log('WeChat push failed; the checkpoint still waits in the runs page.');
}

// Blocks here until an authenticated browser session approves or rejects this
// exact output version. Rejection ends the run with an error; it never continues.
const confirm = await humanCheckpoint({
  stepId: 'confirm-evidence',
  sourceStepId: 'evidence',
  artifactVersion: evidence.artifactVersion
});

const report = await agent({
  stepId: 'report',
  agentRef: agentRef,
  task: {
    instruction: 'Return the complete report as Markdown in the output, not a file link. This version was approved by a human.',
    product: args.product,
    evidence: evidence.output
  }
});

return {
  status: 'approved',
  title: title,
  checkpoint: confirm,
  notify: notify.output,
  evidence: evidence.output,
  report: report.output
};