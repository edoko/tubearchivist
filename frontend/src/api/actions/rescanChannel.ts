import APIClient from '../../functions/APIClient';

export const rescanChannel = (channelId: string) =>
  APIClient<{ task_id: string }>(`/api/channel/${channelId}/rescan/`, { method: 'POST' });

export const loadRescanTask = (taskId: string) =>
  APIClient<{ status: string; result: string | null }>(
    `/api/task/by-id/${encodeURIComponent(taskId)}/`,
  );
