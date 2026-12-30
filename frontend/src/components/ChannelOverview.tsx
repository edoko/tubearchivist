import { Link, useOutletContext } from 'react-router-dom';
import ChannelRescan from './ChannelRescan';
import Routes from '../configuration/routes/RouteList';
import updateChannelSubscription from '../api/actions/updateChannelSubscription';
import FormattedNumber from './FormattedNumber';
import Button from './Button';
import ChannelIcon from './ChannelIcon';
import useIsAdmin from '../functions/useIsAdmin';

type ChannelOverviewProps = {
  channelId: string;
  channelname: string;
  channelSubs: number;
  channelSubscribed: boolean;
  channelThumbUrl: string;
  setRefresh: (status: boolean) => void;
};

const ChannelOverview = ({
  channelId,
  channelSubs,
  channelSubscribed,
  channelname,
  channelThumbUrl,
  setRefresh,
}: ChannelOverviewProps) => {
  const isAdmin = useIsAdmin();
  const context = useOutletContext<{
    refreshChannelNav?: () => void;
    setStartNotification: (status: boolean) => void;
  }>();

  return (
    <>
      <div className="info-box-item">
        <div className="round-img">
          <Link to={Routes.Channel(channelId)}>
            <ChannelIcon channelId={channelId} channelThumbUrl={channelThumbUrl} />
          </Link>
        </div>
        <div>
          <h3>
            <Link to={Routes.ChannelVideo(channelId)}>{channelname}</Link>
          </h3>

          {channelSubs !== null && <FormattedNumber text="Subscribers:" number={channelSubs} />}

          {isAdmin && (
            <>
              {channelSubscribed ? (
                <Button
                  label="Unsubscribe"
                  className="unsubscribe"
                  type="button"
                  title={`Unsubscribe from ${channelname}`}
                  onClick={async () => {
                    await updateChannelSubscription(channelId, false);
                    setRefresh(true);
                  }}
                />
              ) : (
                <Button
                  label="Subscribe"
                  type="button"
                  title={`Subscribe to ${channelname}`}
                  onClick={async () => {
                    await updateChannelSubscription(channelId, true);
                    setRefresh(true);
                  }}
                />
              )}
              {channelSubscribed && context?.refreshChannelNav && (
                <ChannelRescan
                  key={channelId}
                  channelId={channelId}
                  refreshNav={context.refreshChannelNav}
                  setStartNotification={context.setStartNotification}
                />
              )}
            </>
          )}
        </div>
      </div>
    </>
  );
};

export default ChannelOverview;
