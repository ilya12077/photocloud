package ru.photocloud.share;

import android.app.Activity;
import android.content.*;
import android.content.pm.PackageInfo;
import android.content.pm.PackageManager;
import android.content.pm.Signature;
import android.net.Uri;
import android.os.Bundle;
import android.provider.Settings;
import android.view.Gravity;
import android.widget.TextView;
import android.widget.Toast;
import androidx.core.content.FileProvider;
import java.io.*;
import java.net.*;
import java.util.Arrays;

public final class UpdateActivity extends Activity {
    private static final int SETTINGS = 1, INSTALL = 2;
    private static final long LIMIT = 64L * 1024 * 1024;
    private File apk;
    private boolean installing, waitingForPermission;
    private volatile boolean cancelled;
    private long version;

    private static File directory(Context context) {
        return new File(context.getCacheDir(), "updates");
    }

    static void clearOld(Context context, boolean replaced) {
        File[] files = directory(context).listFiles();
        if (files == null) return;
        for (File file : files) {
            if (replaced || System.currentTimeMillis() - file.lastModified() > 86400000L)
                file.delete();
        }
    }

    // Replacing our own package kills the process before onActivityResult.
    public static final class Cleanup extends BroadcastReceiver {
        @Override public void onReceive(Context context, Intent intent) {
            if (Intent.ACTION_MY_PACKAGE_REPLACED.equals(intent.getAction())) clearOld(context, true);
        }
    }

    @Override protected void onCreate(Bundle state) {
        super.onCreate(state);
        version = getIntent().getLongExtra("version", 0);
        TextView status = new TextView(this);
        status.setGravity(Gravity.CENTER);
        status.setText("Скачиваем и проверяем PhotoCloud…\nНазад — отменить");
        setContentView(status);
        if (state != null && state.containsKey("install")) {
            apk = new File(directory(this), state.getString("install"));
            installing = true;
            return;
        }
        waitingForPermission = state != null && state.getBoolean("waiting");
        if (waitingForPermission) return;
        if (getPackageManager().canRequestPackageInstalls()) download();
        else {
            waitingForPermission = true;
            try {
                startActivityForResult(new Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES,
                        Uri.parse("package:" + getPackageName())), SETTINGS);
            } catch (RuntimeException e) { fail("Не удалось открыть настройки установки"); }
        }
    }

    @Override protected void onSaveInstanceState(Bundle state) {
        state.putBoolean("waiting", waitingForPermission);
        if (installing) state.putString("install", apk.getName());
        super.onSaveInstanceState(state);
    }

    @Override protected void onActivityResult(int request, int result, Intent data) {
        super.onActivityResult(request, result, data);
        if (request == SETTINGS && waitingForPermission) {
            waitingForPermission = false;
            if (getPackageManager().canRequestPackageInstalls()) download();
            else fail("Установка из PhotoCloud не разрешена");
        } else if (request == INSTALL) {
            installing = false;
            if (apk != null) apk.delete();
            if (result == RESULT_OK) finish();
            else fail("Обновление не установлено");
        }
    }

    private void fail(String message) {
        Toast.makeText(this, message, Toast.LENGTH_LONG).show();
        finish();
    }

    private void download() {
        try {
            File dir = directory(this);
            if (!dir.isDirectory() && !dir.mkdirs()) throw new IOException();
            apk = File.createTempFile("PhotoCloud-", ".apk", dir);
        } catch (IOException e) { fail("Недоступен кэш приложения"); return; }
        new Thread(() -> {
            try {
                fetch();
                verify();
                runOnUiThread(this::install);
            } catch (Exception e) {
                apk.delete();
                runOnUiThread(() -> {
                    if (!cancelled && !isFinishing()) fail("Не удалось скачать или проверить обновление");
                });
            }
        }, "PhotoCloudDownload").start();
    }

    private void fetch() throws IOException {
        URL url = new URL("https://github.com/ilya12077/photocloud/releases/download/android-v"
                + version + "/PhotoCloud.apk");
        for (int i = 0; i < 4; i++) {
            if (cancelled || !"https".equals(url.getProtocol()) || url.getUserInfo() != null
                    || (url.getPort() != -1 && url.getPort() != 443)
                    || !("github.com".equals(url.getHost()) || "release-assets.githubusercontent.com".equals(url.getHost())
                        || "objects.githubusercontent.com".equals(url.getHost()))) throw new IOException();
            HttpURLConnection conn = (HttpURLConnection) url.openConnection();
            try {
                conn.setInstanceFollowRedirects(false);
                conn.setUseCaches(false);
                conn.setConnectTimeout(12000);
                conn.setReadTimeout(30000);
                conn.setRequestProperty("Accept-Encoding", "identity");
                int code = conn.getResponseCode();
                if (code == 301 || code == 302 || code == 303 || code == 307 || code == 308) {
                    url = new URL(url, conn.getHeaderField("Location"));
                    continue;
                }
                long size = conn.getContentLengthLong();
                if (code != 200 || size > LIMIT) throw new IOException();
                try (InputStream input = conn.getInputStream(); OutputStream out = new FileOutputStream(apk)) {
                    byte[] buf = new byte[65536];
                    long total = 0;
                    int n;
                    while ((n = input.read(buf)) != -1) {
                        total += n;
                        if (cancelled || total > LIMIT) throw new IOException();
                        out.write(buf, 0, n);
                    }
                    if (total == 0 || (size >= 0 && total != size)) throw new IOException();
                }
                return;
            } finally { conn.disconnect(); }
        }
        throw new IOException();
    }

    private void verify() throws PackageManager.NameNotFoundException {
        PackageManager pm = getPackageManager();
        PackageInfo current = pm.getPackageInfo(getPackageName(), PackageManager.GET_SIGNING_CERTIFICATES);
        PackageInfo next = pm.getPackageArchiveInfo(apk.getPath(), PackageManager.GET_SIGNING_CERTIFICATES);
        if (next == null || !getPackageName().equals(next.packageName)
                || next.getLongVersionCode() != version || version <= current.getLongVersionCode()
                || current.signingInfo == null || next.signingInfo == null) throw new SecurityException();
        Signature[] trusted = current.signingInfo.getApkContentsSigners();
        if (trusted == null || trusted.length != 1
                || !Arrays.equals(trusted, next.signingInfo.getApkContentsSigners())) throw new SecurityException();
    }

    private void install() {
        if (cancelled || isFinishing() || isDestroyed()) { apk.delete(); return; }
        try {
            Uri uri = FileProvider.getUriForFile(this, getPackageName() + ".updates", apk);
            startActivityForResult(new Intent(Intent.ACTION_INSTALL_PACKAGE, uri)
                    .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
                    .putExtra(Intent.EXTRA_RETURN_RESULT, true), INSTALL);
            installing = true;
        } catch (RuntimeException e) {
            apk.delete();
            fail("Не удалось открыть установщик Android");
        }
    }

    @Override protected void onDestroy() {
        cancelled = true;
        if (!installing && apk != null) apk.delete();
        super.onDestroy();
    }
}
