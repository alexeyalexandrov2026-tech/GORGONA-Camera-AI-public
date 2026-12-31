// GORGONA Service Worker — handles Web Push notifications.
"use strict";

self.addEventListener("push", event => {
  let data = { title: "GORGONA", body: "New event" };
  try {
    if (event.data) data = event.data.json();
  } catch (_) {}

  const options = {
    body: data.body || "Event detected",
    icon: "/static/icon-192.png",
    badge: "/static/icon-192.png",
    tag: data.event_id || "gorgona-alert",
    renotify: true,
    data: {
      event_id: data.event_id,
      camera_id: data.camera_id,
      url: self.registration.scope
    }
  };

  event.waitUntil(self.registration.showNotification(data.title || "GORGONA", options));
});

self.addEventListener("notificationclick", event => {
  event.notification.close();
  const url = event.notification.data?.url || "/";
  event.waitUntil(
    clients.matchAll({ type: "window", includeUncontrolled: true }).then(windowClients => {
      for (const client of windowClients) {
        if (client.url.startsWith(self.registration.scope) && "focus" in client) {
          return client.focus();
        }
      }
      return clients.openWindow(url);
    })
  );
});
