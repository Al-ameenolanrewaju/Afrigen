(function () {
  'use strict';

  const DISMISS_KEY = 'afrigen-push-prompt-dismissed-until';
  const WEEK_MS = 7 * 24 * 60 * 60 * 1000;

  function base64UrlToUint8Array(value) {
    const padding = '='.repeat((4 - value.length % 4) % 4);
    const base64 = (value + padding).replace(/-/g, '+').replace(/_/g, '/');
    const raw = window.atob(base64);
    const output = new Uint8Array(raw.length);
    for (let i = 0; i < raw.length; i += 1) output[i] = raw.charCodeAt(i);
    return output;
  }

  async function csrfFetch(url, options) {
    const response = await fetch(url, options || {});
    if (!response.ok) {
      let message = 'Afrigen could not enable phone notifications.';
      try { const data = await response.json(); if (data.error) message = data.error; } catch (_) {}
      throw new Error(message);
    }
    return response.json();
  }

  async function getRegistration() {
    if (!('serviceWorker' in navigator) || !('PushManager' in window) || !('Notification' in window)) {
      throw new Error('This browser does not support phone push notifications.');
    }
    return navigator.serviceWorker.ready;
  }

  async function registerDevice(registration) {
    const config = await csrfFetch('/api/push/vapid-public-key', { credentials: 'same-origin' });
    const existing = await registration.pushManager.getSubscription();
    const subscription = existing || await registration.pushManager.subscribe({
      userVisibleOnly: true,
      applicationServerKey: base64UrlToUint8Array(config.publicKey)
    });
    await csrfFetch('/api/push/subscribe', {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ subscription: subscription.toJSON() })
    });
  }

  function showPrompt(message, actionLabel, onEnable) {
    if (document.getElementById('afrigenPushPrompt')) return;
    const panel = document.createElement('section');
    panel.id = 'afrigenPushPrompt';
    panel.setAttribute('role', 'region');
    panel.setAttribute('aria-label', 'Afrigen phone notifications');
    panel.style.cssText = 'position:fixed;z-index:1080;left:16px;right:16px;bottom:18px;max-width:520px;margin:auto;padding:18px;border:1px solid rgba(214,173,101,.5);border-radius:16px;background:#151a22;color:#f5f7fa;box-shadow:0 12px 40px rgba(0,0,0,.4);font:14px/1.5 system-ui,sans-serif';
    const copy = document.createElement('div');
    copy.textContent = message;
    copy.style.cssText = 'margin:0 0 12px;font-weight:600';
    const actions = document.createElement('div');
    actions.style.cssText = 'display:flex;gap:10px;align-items:center;flex-wrap:wrap';
    const enable = document.createElement('button');
    enable.type = 'button';
    enable.textContent = actionLabel;
    enable.style.cssText = 'border:0;border-radius:9px;padding:10px 15px;background:#d6ad65;color:#171717;font-weight:700';
    enable.addEventListener('click', async function () {
      enable.disabled = true;
      try { await onEnable(); panel.remove(); }
      catch (error) { copy.textContent = error.message || 'Could not enable notifications. Try again in browser settings.'; enable.disabled = false; }
    });
    const later = document.createElement('button');
    later.type = 'button';
    later.textContent = 'Not now';
    later.style.cssText = 'border:1px solid #596273;border-radius:9px;padding:9px 13px;background:transparent;color:#e8edf4';
    later.addEventListener('click', function () {
      try { localStorage.setItem(DISMISS_KEY, String(Date.now() + WEEK_MS)); } catch (_) {}
      panel.remove();
    });
    actions.append(enable, later);
    panel.append(copy, actions);
    document.body.appendChild(panel);
  }

  async function start() {
    if (!('serviceWorker' in navigator) || !('PushManager' in window) || !('Notification' in window)) return;
    let registration;
    try { registration = await getRegistration(); } catch (_) { return; }

    if (Notification.permission === 'granted') {
      try { await registerDevice(registration); } catch (error) { console.warn('Afrigen push registration:', error.message); }
      return;
    }
    if (Notification.permission === 'denied') return;

    const isAppleMobile = /iPhone|iPad|iPod/.test(navigator.userAgent);
    const isInstalled = window.matchMedia('(display-mode: standalone)').matches || window.navigator.standalone === true;
    if (isAppleMobile && !isInstalled) {
      showPrompt('To receive Afrigen alerts on iPhone or iPad, first add Afrigen to your Home Screen, then open it from there.', 'Got it', async function () {
        localStorage.setItem(DISMISS_KEY, String(Date.now() + WEEK_MS));
      });
      return;
    }

    try {
      if (Number(localStorage.getItem(DISMISS_KEY) || 0) > Date.now()) return;
    } catch (_) {}
    showPrompt('Get important Afrigen updates on this phone, including when your media is ready. You can change this permission in your browser settings.', 'Enable phone notifications', async function () {
      const permission = await Notification.requestPermission();
      if (permission !== 'granted') {
        if (permission === 'denied') throw new Error('Notifications are blocked for Afrigen. You can enable them in your browser or phone settings.');
        throw new Error('Notification permission was not granted.');
      }
      await registerDevice(registration);
    });
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start, { once: true });
  else start();
})();
