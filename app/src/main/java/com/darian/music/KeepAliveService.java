package com.darian.music;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Intent;
import android.graphics.drawable.Icon;
import android.media.AudioManager;
import android.media.MediaMetadata;
import android.media.session.MediaSession;
import android.media.session.PlaybackState;
import android.os.Build;
import android.os.Handler;
import android.os.IBinder;
import android.os.Looper;

/** Foreground media service: keeps the app alive and shows prev / play-pause / next in the notification shade and lock screen. */
public class KeepAliveService extends Service {
    static final String CH = "darian_play";
    static volatile String title = "", artist = "";
    static volatile boolean playing = false;
    static volatile long pos = 0, dur = 0;
    static volatile KeepAliveService inst;
    private final Handler h = new Handler(Looper.getMainLooper());
    private MediaSession session;
    private boolean hasFocus = false;
    private final AudioManager.OnAudioFocusChangeListener focusL = change -> {
        // another app (e.g. Chrome video) started playing: pause ours instead of fighting for the media buttons
        if (change == AudioManager.AUDIOFOCUS_LOSS || change == AudioManager.AUDIOFOCUS_LOSS_TRANSIENT) {
            hasFocus = false;
            MainActivity.cmd("pause");
        }
    };

    static void setState(String t, String a, boolean p, long ps, long d) {
        title = t; artist = a; playing = p; pos = ps; dur = d;
        final KeepAliveService s = inst;
        if (s != null) s.h.post(s::refresh);
    }

    @Override public IBinder onBind(Intent i) { return null; }

    @Override public void onCreate() {
        super.onCreate();
        inst = this;
        NotificationManager nm = (NotificationManager) getSystemService(NOTIFICATION_SERVICE);
        if (Build.VERSION.SDK_INT >= 26) {
            nm.createNotificationChannel(new NotificationChannel(CH, "DARIAN MUSIC", NotificationManager.IMPORTANCE_LOW));
        }
        session = new MediaSession(this, "darian");
        session.setCallback(new MediaSession.Callback() {
            @Override public void onPlay() { MainActivity.cmd("play"); }
            @Override public void onPause() { MainActivity.cmd("pause"); }
            @Override public void onSkipToNext() { MainActivity.cmd("next"); }
            @Override public void onSkipToPrevious() { MainActivity.cmd("prev"); }
            @Override public void onSeekTo(long p) { MainActivity.cmd("seek:" + p); }
        });
    }

    @Override public int onStartCommand(Intent intent, int flags, int startId) {
        if (intent != null && intent.getAction() != null) MainActivity.cmd(intent.getAction());
        startForeground(1, build());
        refresh();
        return START_STICKY;
    }

    private PendingIntent act(String a, int code) {
        Intent i = new Intent(this, KeepAliveService.class).setAction(a);
        int fl = PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE;
        return Build.VERSION.SDK_INT >= 26 ? PendingIntent.getForegroundService(this, code, i, fl)
                                           : PendingIntent.getService(this, code, i, fl);
    }

    private Notification build() {
        Intent open = new Intent(this, MainActivity.class).addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP);
        PendingIntent pi = PendingIntent.getActivity(this, 0, open,
                PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
        Notification.Builder b = Build.VERSION.SDK_INT >= 26 ? new Notification.Builder(this, CH) : new Notification.Builder(this);
        b.setContentTitle(title.isEmpty() ? "DARIAN MUSIC" : title)
                .setContentText(artist.isEmpty() ? "پخش‌کننده در حال اجراست" : artist)
                .setSmallIcon(android.R.drawable.ic_media_play)
                .setContentIntent(pi)
                .setOngoing(playing)
                .setShowWhen(false)
                .setVisibility(Notification.VISIBILITY_PUBLIC)
                .addAction(new Notification.Action.Builder(Icon.createWithResource(this, android.R.drawable.ic_media_previous), "قبلی", act("prev", 1)).build())
                .addAction(new Notification.Action.Builder(Icon.createWithResource(this,
                        playing ? android.R.drawable.ic_media_pause : android.R.drawable.ic_media_play),
                        playing ? "توقف" : "پخش", act("toggle", 2)).build())
                .addAction(new Notification.Action.Builder(Icon.createWithResource(this, android.R.drawable.ic_media_next), "بعدی", act("next", 3)).build())
                .setStyle(new Notification.MediaStyle()
                        .setMediaSession(session.getSessionToken())
                        .setShowActionsInCompactView(0, 1, 2));
        return b.build();
    }

    private void refresh() {
        if (session == null) return;
        AudioManager am = (AudioManager) getSystemService(AUDIO_SERVICE);
        if (playing && !hasFocus) {
            hasFocus = am.requestAudioFocus(focusL, AudioManager.STREAM_MUSIC, AudioManager.AUDIOFOCUS_GAIN)
                    == AudioManager.AUDIOFOCUS_REQUEST_GRANTED;
        } else if (!playing && hasFocus) {
            am.abandonAudioFocus(focusL);
            hasFocus = false;
        }
        // only claim media buttons while actually playing, so other apps' media (Chrome, YouTube...) keep theirs
        session.setActive(playing);
        MediaMetadata.Builder mb = new MediaMetadata.Builder()
                .putString(MediaMetadata.METADATA_KEY_TITLE, title)
                .putString(MediaMetadata.METADATA_KEY_ARTIST, artist);
        if (dur > 0) mb.putLong(MediaMetadata.METADATA_KEY_DURATION, dur);
        session.setMetadata(mb.build());
        session.setPlaybackState(new PlaybackState.Builder()
                .setActions(PlaybackState.ACTION_PLAY | PlaybackState.ACTION_PAUSE | PlaybackState.ACTION_PLAY_PAUSE
                        | PlaybackState.ACTION_SKIP_TO_NEXT | PlaybackState.ACTION_SKIP_TO_PREVIOUS | PlaybackState.ACTION_SEEK_TO)
                .setState(playing ? PlaybackState.STATE_PLAYING : PlaybackState.STATE_PAUSED, pos, playing ? 1f : 0f)
                .build());
        ((NotificationManager) getSystemService(NOTIFICATION_SERVICE)).notify(1, build());
    }

    @Override public void onDestroy() {
        inst = null;
        if (session != null) { session.setActive(false); session.release(); }
        super.onDestroy();
    }
}
