import { useEffect, useState } from 'react';
import { loadRescanTask, rescanChannel } from '../api/actions/rescanChannel';
import Button from './Button';

type Props = {
  channelId: string;
  refreshNav: () => void;
  setStartNotification: (status: boolean) => void;
};

const ChannelRescan = ({ channelId, refreshNav, setStartNotification }: Props) => {
  const key = `channel-rescan:${channelId}`;
  const [taskId, setTaskId] = useState(() => sessionStorage.getItem(key));
  const [sending, setSending] = useState(false);
  const [message, setMessage] = useState('');

  const start = async () => {
    setSending(true);
    setMessage('');
    try {
      const { data, error, status } = await rescanChannel(channelId);
      if (status !== 202 || !data?.task_id) {
        setMessage(error?.error || 'Unable to start the channel rescan.');
        return;
      }
      sessionStorage.setItem(key, data.task_id);
      setTaskId(data.task_id);
      setStartNotification(true);
    } catch (error) {
      setMessage((error as Error).message || 'Unable to start the channel rescan.');
    } finally {
      setSending(false);
    }
  };

  useEffect(() => {
    if (!taskId) return;
    let disposed = false;
    let timer: number;
    let misses = 0;

    const finish = (summary: string) => {
      sessionStorage.removeItem(key);
      setTaskId(null);
      setMessage(summary);
      refreshNav();
    };

    const poll = async () => {
      try {
        const { data, status } = await loadRescanTask(taskId);
        if (disposed) return;
        // Celery stores the task record when the worker starts.
        if (status === 404) {
          misses++;
          setMessage('Waiting for a worker…');
        } else if (data?.status === 'SUCCESS') {
          finish(data.result || 'Channel rescan complete.');
          return;
        } else if (data?.status === 'REVOKED') {
          finish('Channel rescan stopped.');
          return;
        } else if (data?.status === 'FAILURE' || data?.status === 'FAILED') {
          finish('Channel rescan failed. Try again.');
          return;
        } else if (data?.status) {
          misses = 0;
          setMessage('Scanning channel…');
          setStartNotification(true);
        } else {
          throw new Error();
        }
      } catch {
        if (disposed) return;
        misses++;
        setMessage('Retrying status check…');
      }
      if (misses > 30) {
        finish('Rescan status unavailable. Retry to check for an active scan.');
        return;
      }
      timer = window.setTimeout(poll, 1000);
    };

    poll();
    return () => {
      disposed = true;
      window.clearTimeout(timer);
    };
  }, [key, taskId, refreshNav, setStartNotification]);

  return (
    <>
      <Button
        type="button"
        label={taskId || sending ? 'Scanning…' : 'Rescan Channel'}
        title="Add new channel videos to the download queue"
        disabled={sending || !!taskId}
        onClick={start}
      />
      <p role="status">{message || (sending ? 'Requesting channel rescan…' : '')}</p>
    </>
  );
};

export default ChannelRescan;
