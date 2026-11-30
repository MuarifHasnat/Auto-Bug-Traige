import Echo from 'laravel-echo';
import Pusher from 'pusher-js';

window.Pusher = Pusher;
const reverb = window.reverbConfig || {};

if (reverb.key && reverb.host) {
    window.Echo = new Echo({
        broadcaster: 'reverb',
        key: reverb.key,
        wsHost: reverb.host,
        wsPort: Number(reverb.port || 8080),
        wssPort: Number(reverb.port || 8080),
        forceTLS: reverb.scheme === 'https',
        enabledTransports: reverb.scheme === 'https' ? ['ws', 'wss'] : ['ws'],
        authEndpoint: '/broadcasting/auth',
    });
}
