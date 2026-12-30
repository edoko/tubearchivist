import { Fragment, useEffect, useState } from 'react';
import loadNotifications, {
  NotificationPages,
  NotificationResponseType,
} from '../api/loader/loadNotifications';
import iconStop from '/img/icon-stop.svg';
import stopTaskByName from '../api/actions/stopTaskByName';
import { ApiResponseType } from '../functions/APIClient';

type NotificationsProps = {
  pageName: NotificationPages;
  includeReindex?: boolean;
  update?: boolean;
  waitForTask?: string;
  setShouldRefresh?: (isDone: boolean) => void;
};

const Notifications = ({
  pageName,
  includeReindex = false,
  update,
  waitForTask,
  setShouldRefresh,
}: NotificationsProps) => {
  const [notificationResponse, setNotificationResponse] =
    useState<ApiResponseType<NotificationResponseType>>();

  const { data: notificationResponseData } = notificationResponse ?? {};

  useEffect(() => {
    // A newly queued task can take time to reach a worker.
    let disposed = false;
    let waiting = !!waitForTask;
    const deadline = Date.now() + 30000;
    const intervalId = setInterval(async () => {
      const notifications = await loadNotifications(pageName, includeReindex);
      if (disposed) return;
      const { data: notificationsData } = notifications ?? {};

      if (waiting && notificationsData?.some(item => item.id === waitForTask)) {
        waiting = false;
      }
      if (notificationsData?.length === 0) {
        setNotificationResponse(notifications);
        if (waiting && Date.now() < deadline) return;
        clearInterval(intervalId);
        setShouldRefresh?.(true);
        return;
      } else {
        setShouldRefresh?.(false);
      }

      setNotificationResponse(notifications);
    }, 1000);

    return () => {
      disposed = true;
      clearInterval(intervalId);
    };
  }, [pageName, update, waitForTask, setShouldRefresh, includeReindex]);

  if (notificationResponseData?.length === 0) {
    return [];
  }

  return (
    <>
      {notificationResponseData?.map(notification => (
        <div
          id={notification.id}
          className={`notification ${notification.level}`}
          key={notification.id}
        >
          <h3>{notification.title}</h3>
          <p>
            {notification.messages.map?.(message => {
              return (
                <Fragment key={message}>
                  {message}
                  <br />
                </Fragment>
              );
            }) || notification.messages}
          </p>
          <div className="task-control-icons">
            {notification['api_stop'] && notification.command !== 'STOP' && (
              <img
                src={iconStop}
                id="stop-icon"
                title="Stop Task"
                alt="stop icon"
                onClick={async () => {
                  await stopTaskByName(notification.id);
                }}
              />
            )}
          </div>
          <div
            className="notification-progress-bar"
            style={{ width: `${notification.progress * 100 || 0}%` }}
          ></div>
        </div>
      ))}
    </>
  );
};

export default Notifications;
