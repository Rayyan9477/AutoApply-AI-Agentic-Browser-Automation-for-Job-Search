/** Application run timeline — ordered lifecycle steps with per-step state, derived from the
 *  application's apply mode + current status. Ported from the design prototype's `appTimeline()`.
 *  Pure and deterministic so it is unit-tested directly. */

export type TimelineState =
  | 'done'
  | 'current'
  | 'upcoming'
  | 'failed'
  | 'rejected'
  | 'withdrawn'
  | 'simulated'
  | 'unconfirmed';

export interface TimelineStep {
  key: string;
  label: string;
  desc: string;
  state: TimelineState;
  diag?: string;
}

export interface TimelineOpts {
  /** The real failure reason (application notes); shown on the failed step. */
  notes?: string | null;
  /** When explicitly false, the legacy "simulated" terminal step is not produced. */
  liveApply?: boolean;
}

export function buildAppTimeline(mode: string, status: string, opts?: TimelineOpts): TimelineStep[] {
  const defs = [
    { key: 'queued', label: 'Queued', desc: 'Added to the apply queue' },
    { key: 'pending_review', label: 'Pending review', desc: 'Waiting for your approval' },
    {
      key: 'approved',
      label: 'Approved',
      desc:
        mode === 'autonomous'
          ? 'Auto-approved · autonomous mode'
          : mode === 'batch'
            ? 'Approved in a batch'
            : 'Approved by you',
    },
    { key: 'applying', label: 'Applying', desc: 'Agent submitting the application' },
    { key: 'applied', label: 'Applied', desc: 'Application submitted successfully' },
    { key: 'interview', label: 'Interview scheduled', desc: 'Recruiter reached out' },
    { key: 'offer', label: 'Offer received', desc: 'Congratulations — an offer landed' },
  ];

  // Review mode has an explicit approval gate; other modes skip it.
  const path = defs.filter((s) => (mode === 'review' ? true : s.key !== 'pending_review'));
  const order = path.map((s) => s.key);
  const idxOf = (k: string) => order.indexOf(k);
  const applyingIdx = idxOf('applying');

  let reachedIdx: number;
  let terminal: { label: string; desc: string; state: TimelineState } | null = null;
  if (status === 'rejected') {
    reachedIdx = idxOf('applied');
    terminal = { label: 'Rejected', desc: 'Employer passed after reviewing the application', state: 'rejected' };
  } else if (status === 'withdrawn') {
    reachedIdx = Math.max(idxOf('approved'), idxOf('queued'));
    terminal = { label: 'Withdrawn', desc: 'You withdrew this application', state: 'withdrawn' };
  } else if (status === 'simulated' && opts?.liveApply !== false) {
    // The worker ran (queued -> applying) but live apply is off: it ends here, never "Applied".
    reachedIdx = applyingIdx;
    terminal = {
      label: 'Practice run',
      desc: 'Nothing was submitted',
      state: 'simulated',
    };
  } else if (status === 'unconfirmed') {
    // The form may have gone through: the run ends here until the user checks and tells us.
    reachedIdx = applyingIdx;
    terminal = {
      label: 'Unconfirmed',
      desc: 'We could not confirm submission - check your email or the site',
      state: 'unconfirmed',
    };
  } else if (status === 'failed') {
    reachedIdx = applyingIdx;
  } else {
    reachedIdx = idxOf(status);
  }

  const steps: TimelineStep[] = [];
  path.forEach((s, p) => {
    let state: TimelineState;
    if (status === 'failed') {
      if (p < applyingIdx) state = 'done';
      else if (p === applyingIdx) state = 'failed';
      else return;
    } else if (terminal) {
      if (p <= reachedIdx) state = 'done';
      else return;
    } else if (p < reachedIdx) {
      state = 'done';
    } else if (p === reachedIdx) {
      state = 'current';
    } else {
      state = 'upcoming';
    }

    const step: TimelineStep = { key: s.key, label: s.label, desc: s.desc, state };
    if (state === 'failed') {
      step.desc = '';
      step.diag = opts?.notes || undefined;
    }
    steps.push(step);
  });

  if (terminal) {
    steps.push({ key: terminal.state, label: terminal.label, desc: terminal.desc, state: terminal.state });
  }
  return steps;
}

/** Timeline for the manual-apply flow (live apply off): Saved -> Applied -> Interview -> Offer. */
export function buildManualTimeline(status: string): TimelineStep[] {
  const defs = [
    { key: 'saved', label: 'Saved', desc: 'Added to your pipeline' },
    { key: 'applied', label: 'Applied', desc: 'You applied on the employer site' },
    { key: 'interview', label: 'Interview', desc: 'Recruiter reached out' },
    { key: 'offer', label: 'Offer', desc: 'An offer landed' },
  ];
  const order = defs.map((d) => d.key);

  let reachedIdx: number;
  let terminal: { label: string; desc: string; state: TimelineState } | null = null;
  if (status === 'rejected') {
    reachedIdx = order.indexOf('applied');
    terminal = { label: 'Rejected', desc: 'Employer passed after reviewing the application', state: 'rejected' };
  } else if (status === 'withdrawn') {
    reachedIdx = order.indexOf('saved');
    terminal = { label: 'Withdrawn', desc: 'You withdrew this application', state: 'withdrawn' };
  } else {
    const idx = order.indexOf(status);
    reachedIdx = idx >= 0 ? idx : 0; // pending_review/queued/approved/simulated/failed/applying -> Saved
  }

  const steps: TimelineStep[] = [];
  defs.forEach((d, p) => {
    let state: TimelineState;
    if (terminal) {
      if (p <= reachedIdx) state = 'done';
      else return;
    } else if (p < reachedIdx) state = 'done';
    else if (p === reachedIdx) state = 'current';
    else state = 'upcoming';
    steps.push({ key: d.key, label: d.label, desc: d.desc, state });
  });
  if (terminal) steps.push({ key: terminal.state, label: terminal.label, desc: terminal.desc, state: terminal.state });
  return steps;
}
