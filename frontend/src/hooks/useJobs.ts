import { useQuery, useMutation, useQueryClient, keepPreviousData } from '@tanstack/react-query';
import * as jobService from '@/services/jobService';
import type { JobSearchRequest, ManualJobRequest } from '@/types/job';

const JOBS_KEY = ['jobs'] as const;

/** Fetch paginated job listings. */
export function useJobs(page = 1, pageSize = 20, status?: string) {
  return useQuery({
    queryKey: [...JOBS_KEY, 'list', page, pageSize, status],
    queryFn: () => jobService.listJobs(page, pageSize, status),
    placeholderData: keepPreviousData,
  });
}

/** Fetch a single job by ID. */
export function useJob(jobId: string | undefined) {
  return useQuery({
    queryKey: [...JOBS_KEY, 'detail', jobId],
    queryFn: () => jobService.getJob(jobId!),
    enabled: !!jobId,
  });
}

/** Search for jobs across platforms. */
export function useSearchJobs() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (request: JobSearchRequest) => jobService.searchJobs(request),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: JOBS_KEY });
    },
  });
}

/** Analyze a job's match score. */
export function useAnalyzeJob() {
  return useMutation({
    mutationFn: ({ jobId, resumeId }: { jobId: string; resumeId?: string }) =>
      jobService.analyzeJob(jobId, resumeId),
  });
}

/** Add a job by hand; refreshes every job query so the new posting shows up. */
export function useCreateManualJob() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (request: ManualJobRequest) => jobService.createManualJob(request),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: JOBS_KEY });
    },
  });
}
