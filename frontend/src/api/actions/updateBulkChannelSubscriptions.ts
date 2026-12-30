import APIClient from '../../functions/APIClient';

const updateBulkChannelSubscriptions = async (
  channelIds: string,
  status: boolean,
  rescanAfterSubscribe = false,
) => {
  const channels = [];
  const containsMultiple = channelIds.includes('\n');

  if (containsMultiple) {
    const youtubeChannelIds = channelIds.split('\n');

    youtubeChannelIds.forEach(channelId => {
      if (channelId.trim()) {
        channels.push({ channel_id: channelId, channel_subscribed: status });
      }
    });
  } else {
    channels.push({ channel_id: channelIds, channel_subscribed: status });
  }

  return APIClient<{ task_id?: string }>('/api/channel/', {
    method: 'POST',
    body: {
      data: channels,
      ...(status && rescanAfterSubscribe && { rescan_after_subscribe: true }),
    },
  });
};

export default updateBulkChannelSubscriptions;
