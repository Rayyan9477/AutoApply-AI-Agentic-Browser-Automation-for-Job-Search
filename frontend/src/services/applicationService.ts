import api, { LLM_TIMEOUT_MS } from './api';
import { saveBlob } from '@/lib/download';
import { parseIntervention } from '@/lib/interventions';
import type {
  Application,
  ApplicationCreate,
  ApplicationStatus,
  ApplicationNotesUpdate,
  ApplicationStatusUpdate,
  ApplicationListResponse,
  InterventionRequest,
  InterventionResponseBody,
  RunEvidence,
} from '@/types/application';

/** Create a single job application. */
export async function createApplication(
  data: ApplicationCreate,
): Promise<Application & { already_existed: boolean }> {
  const res = await api.post<Application>('/applications/', data);
  // 201 = created, 200 = an active application already existed for this job.
  return { ...res.data, already_existed: res.status === 200 };
}

/** List applications with pagination and optional status filter. */
export async function listApplications(
  page = 1,
  pageSize = 20,
  status?: string,
): Promise<ApplicationListResponse> {
  const params: Record<string, string | number> = { page, page_size: pageSize };
  if (status) params['status'] = status;
  const { data } = await api.get<ApplicationListResponse>('/applications/', { params });
  return data;
}

/** Get a single application by ID. */
export async function getApplication(appId: string): Promise<Application> {
  const { data } = await api.get<Application>(`/applications/${appId}`);
  return data;
}

/** Approve a pending application for automated submission. */
export async function approveApplication(appId: string): Promise<Application> {
  const { data } = await api.put<Application>(`/applications/${appId}/approve`);
  return data;
}

/** Pending human-in-the-loop requests (reconnect / reload recovery for the WS event). */
export async function listPendingInterventions(): Promise<InterventionRequest[]> {
  const { data } = await api.get<unknown>('/applications/interventions/pending');
  if (!Array.isArray(data)) return [];
  return data.map(parseIntervention).filter((x): x is InterventionRequest => x !== null);
}

/**
 * Answer, approve, reject or dismiss one pending request. 404 = unknown or expired request;
 * 409 = the application is no longer applying.
 */
export async function respondToIntervention(
  appId: string,
  body: InterventionResponseBody,
): Promise<{ accepted: boolean }> {
  const { data } = await api.post<{ accepted: boolean }>(`/applications/${appId}/intervention`, body);
  return data;
}

/** Evidence of the latest live-apply run, or null when the application has no run (404). */
export async function getRunEvidence(appId: string): Promise<RunEvidence | null> {
  try {
    const { data } = await api.get<RunEvidence>(`/applications/${appId}/run`);
    return data;
  } catch (err) {
    if ((err as { status_code?: number } | null)?.status_code === 404) return null;
    throw err;
  }
}

/** Approve and enqueue a set of staged applications together. Returns the count approved. */
export async function bulkApprove(applicationIds: string[]): Promise<{ approved: number }> {
  const { data } = await api.post<{ approved: number }>('/applications/bulk-approve', {
    application_ids: applicationIds,
  });
  return data;
}

/**
 * Manually move an application to `status` (optionally with notes). The backend only accepts the
 * transitions in `ALLOWED_TRANSITIONS` (mirrored by `nextStatuses`); anything else is a 409.
 */
export async function updateStatus(
  appId: string,
  status: ApplicationStatus,
  notes?: string | null,
): Promise<Application> {
  const body: ApplicationStatusUpdate = notes === undefined ? { status } : { status, notes };
  const { data } = await api.put<Application>(`/applications/${appId}/status`, body);
  return data;
}

/** Set or clear (null) the user's own notes. Never changes the status or the system note. */
export async function updateNotes(appId: string, userNotes: string | null): Promise<Application> {
  const body: ApplicationNotesUpdate = { user_notes: userNotes };
  const { data } = await api.patch<Application>(`/applications/${appId}/notes`, body);
  return data;
}

/**
 * Re-queue a failed, simulated or withdrawn application and dispatch it again per its apply mode.
 * 409 when the status is not retryable or another active application exists for the same job.
 */
export async function retryApplication(appId: string): Promise<Application> {
  const { data } = await api.post<Application>(`/applications/${appId}/retry`);
  return data;
}

/** Delete an application by ID. */
export async function deleteApplication(appId: string): Promise<void> {
  await api.delete(`/applications/${appId}`);
}

/** Generate (LLM) and store a cover letter; the response carries the stored key. */
export async function generateCoverLetter(
  appId: string,
): Promise<{ application_id: string; cover_letter_path: string | null }> {
  const { data } = await api.post<{ application_id: string; cover_letter_path: string | null }>(
    `/applications/${appId}/cover-letter`,
    undefined,
    { timeout: LLM_TIMEOUT_MS },
  );
  return data;
}

/** The stored cover letter's text for in-app reading (`GET .../cover-letter/text`; 404 when none). */
export interface CoverLetterText {
  text: string;
  format: 'pdf' | 'docx';
}

export async function fetchCoverLetterText(appId: string): Promise<CoverLetterText> {
  const { data } = await api.get<CoverLetterText>(`/applications/${appId}/cover-letter/text`);
  return data;
}

/**
 * Download the stored cover letter. The endpoint is bearer-gated, so fetch it as a blob through
 * the api client and hand it to the browser via a transient object URL. `filename` includes the
 * extension (the server infers the format from the stored key).
 */
export async function downloadCoverLetter(appId: string, filename: string): Promise<void> {
  const { data } = await api.get<Blob>(`/applications/${appId}/cover-letter/download`, {
    responseType: 'blob',
  });
  saveBlob(data, filename);
}
