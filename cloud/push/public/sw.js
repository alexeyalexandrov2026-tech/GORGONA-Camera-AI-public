"use strict";
self.addEventListener("push", event => {
  let value = {};
  try { value = event.data.json() || {}; } catch {}
  event.waitUntil(self.registration.showNotification(String(value.title || "GORGONA"), {
    body:String(value.body || "Новое событие"), tag:String(value.event_id || "gorgona"),
    icon:"/icon-192.png", badge:"/icon-192.png"
  }));
});
self.addEventListener("notificationclick", event => {
  event.notification.close();
  event.waitUntil(self.clients.openWindow("/"));
});
