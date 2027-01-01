import type { ToolStepPart } from '../types/message';

/** Shared by streaming, replay and collapsed/expanded receipts. No text inference. */
export function toolStepState({
  business_facts: businessFacts, execution_status: executionStatus, status, projection_conflict: projected,
}: Pick<ToolStepPart, 'business_facts' | 'execution_status' | 'status' | 'projection_conflict'>, notStarted = false) {
  const business = businessFacts?.business_status;
  const stage = businessFacts?.submission_state;
  const restricted = businessFacts?.restricted === true;
  const pending = executionStatus === 'confirmation_required' || stage === 'confirmation_required';
  const isCancelled = executionStatus === 'cancelled' || business === 'cancelled' || status === 'cancelled';
  const undispatched = notStarted || executionStatus === 'not_started' || business === 'not_started' || businessFacts?.dispatch === 'not_started'
    || stage === 'not_dispatched' || stage === 'not_started' || stage === 'not_submitted';
  const unknown = !status || status === 'unknown';
  const conflict = projected || business === 'success' && !restricted && !undispatched && !isCancelled && !pending
    && (status === 'error' || stage === 'failed' || stage === 'not_accepted');
  const partial = !restricted && (executionStatus === 'partial' || stage === 'partial'
    || business === 'partial' || businessFacts?.coverage === 'partial');
  const successful = !partial && !conflict && status === 'completed' && business === 'success' && !executionStatus
    && (!stage || stage === 'completed') && !undispatched && !restricted;
  const uncertain = conflict || unknown || restricted || executionStatus === 'uncertain' || business === 'unknown'
    || stage === 'uncertain' || stage === 'acceptance_unknown' || stage === 'outcome_unknown';
  const failed = !uncertain && !undispatched && !pending && !isCancelled && (status === 'error' || business === 'error' || business === 'timeout'
    || stage === 'not_accepted' || stage === 'failed');
  const accepted = status === 'completed' && !uncertain && !failed && !pending && !isCancelled
    && !undispatched && !partial && (!business || business === 'waiting' || business === 'success')
    && (!stage || stage === 'accepted' || stage === 'submitted')
    && (executionStatus === 'accepted' || stage === 'accepted' || stage === 'submitted');
  return { business, stage, restricted, pending, isCancelled, undispatched, unknown, conflict,
    successful, uncertain, failed, partial, accepted };
}
