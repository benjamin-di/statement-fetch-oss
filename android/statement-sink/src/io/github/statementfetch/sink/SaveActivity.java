package io.github.statementfetch.sink;

import android.app.Activity;
import android.content.ContentResolver;
import android.content.ContentValues;
import android.content.Intent;
import android.database.Cursor;
import android.net.Uri;
import android.os.Bundle;
import android.provider.MediaStore;
import android.provider.OpenableColumns;
import android.util.Log;

import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.util.Collections;
import java.util.HashSet;
import java.util.Locale;
import java.util.Set;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/**
 * Translucent zero-UI receiver activity that captures exported financial statements
 * (ACTION_SEND / ACTION_VIEW content:// intents) into Download/StatementSink/ via MediaStore
 * without pushing the source banking app into the background long enough to trigger re-lock.
 */
public final class SaveActivity extends Activity {

    private static final String TAG = "StatementSink";
    private static final Uri DOWNLOADS_URI = Uri.parse("content://media/external/downloads");
    private static final String COL_IS_PENDING = "is_pending";
    private static final String COL_RELATIVE_PATH = "relative_path";
    private static final String TARGET_RELATIVE_PATH = "Download/StatementSink/";
    private static final int COPY_BUFFER_SIZE = 16384;

    private static final Set<String> ALLOWED_AUTHORITIES;
    static {
        Set<String> allowed = new HashSet<String>();
        allowed.add("com.revolut.revolut.provider");
        ALLOWED_AUTHORITIES = Collections.unmodifiableSet(allowed);
    }

    private static final ExecutorService EXECUTOR = Executors.newSingleThreadExecutor();

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);

        final Intent intent = getIntent();
        if (intent == null) {
            finish();
            return;
        }

        final Uri src = extractSourceUri(intent);
        if (src == null) {
            Log.w(TAG, "Ignoring intent with no source URI");
            finish();
            return;
        }

        if (!"content".equals(src.getScheme())) {
            Log.w(TAG, "Refusing non-content URI scheme: " + src.getScheme());
            finish();
            return;
        }

        final String authority = src.getAuthority();
        if (authority == null || !ALLOWED_AUTHORITIES.contains(authority)) {
            Log.w(TAG, "Refusing disallowed content authority: " + authority);
            finish();
            return;
        }

        final String mimeType = resolveMimeType(intent, src);
        final String displayName = buildUniqueFilename(resolveDisplayName(src, mimeType));

        // Copy on a worker thread and call finish() inside the worker finally block
        // so Android keeps the transient URI read grant alive until copy completes.
        EXECUTOR.execute(new Runnable() {
            @Override
            public void run() {
                try {
                    copyToMediaStore(src, displayName, mimeType);
                } catch (Exception exc) {
                    Log.e(TAG, "Failed to save statement: " + exc.getMessage(), exc);
                } finally {
                    finish();
                }
            }
        });
    }

    private static Uri extractSourceUri(Intent intent) {
        String action = intent.getAction();
        if (Intent.ACTION_SEND.equals(action)) {
            Uri stream = intent.getParcelableExtra(Intent.EXTRA_STREAM);
            if (stream != null) {
                return stream;
            }
        }
        return intent.getData();
    }

    private String resolveMimeType(Intent intent, Uri src) {
        String type = intent.getType();
        if (type == null || type.trim().isEmpty() || "*/*".equals(type)) {
            type = getContentResolver().getType(src);
        }
        if (type == null || type.trim().isEmpty()) {
            return "application/octet-stream";
        }
        return type.trim();
    }

    private String resolveDisplayName(Uri src, String mimeType) {
        String rawName = null;
        Cursor cursor = null;
        try {
            cursor = getContentResolver().query(
                    src,
                    new String[] { OpenableColumns.DISPLAY_NAME },
                    null,
                    null,
                    null);
            if (cursor != null && cursor.moveToFirst()) {
                int idx = cursor.getColumnIndex(OpenableColumns.DISPLAY_NAME);
                if (idx >= 0) {
                    rawName = cursor.getString(idx);
                }
            }
        } catch (Exception exc) {
            Log.w(TAG, "Display name query failed: " + exc.getMessage());
        } finally {
            if (cursor != null) {
                cursor.close();
            }
        }

        if (rawName == null || rawName.trim().isEmpty()) {
            rawName = src.getLastPathSegment();
        }
        String sanitized = sanitizeBasename(rawName);
        if (sanitized.isEmpty()) {
            sanitized = "statement" + defaultExtension(mimeType);
        } else if (!sanitized.contains(".")) {
            sanitized = sanitized + defaultExtension(mimeType);
        }
        return sanitized;
    }

    private static String sanitizeBasename(String raw) {
        if (raw == null) {
            return "";
        }
        int slash = Math.max(raw.lastIndexOf('/'), raw.lastIndexOf('\\'));
        String base = slash >= 0 ? raw.substring(slash + 1) : raw;
        StringBuilder sb = new StringBuilder(base.length());
        for (int i = 0; i < base.length(); i++) {
            char c = base.charAt(i);
            if ((c >= 'a' && c <= 'z')
                    || (c >= 'A' && c <= 'Z')
                    || (c >= '0' && c <= '9')
                    || c == '.'
                    || c == '_'
                    || c == '-') {
                sb.append(c);
            } else {
                sb.append('_');
            }
        }
        String out = sb.toString();
        while (out.startsWith(".")) {
            out = out.substring(1);
        }
        if (out.length() > 140) {
            out = out.substring(0, 140);
        }
        return out;
    }

    private static String defaultExtension(String mimeType) {
        String low = mimeType == null ? "" : mimeType.toLowerCase(Locale.US);
        if (low.contains("pdf")) {
            return ".pdf";
        }
        if (low.contains("csv") || low.contains("comma-separated")) {
            return ".csv";
        }
        if (low.contains("spreadsheetml")) {
            return ".xlsx";
        }
        if (low.contains("ms-excel")) {
            return ".xls";
        }
        if (low.contains("text/plain")) {
            return ".txt";
        }
        return ".bin";
    }

    private static String buildUniqueFilename(String baseName) {
        return System.currentTimeMillis() + "-" + baseName;
    }

    private void copyToMediaStore(Uri src, String displayName, String mimeType) throws IOException {
        ContentResolver resolver = getContentResolver();
        ContentValues values = new ContentValues();
        values.put(MediaStore.MediaColumns.DISPLAY_NAME, displayName);
        values.put(MediaStore.MediaColumns.MIME_TYPE, mimeType);
        values.put(COL_RELATIVE_PATH, TARGET_RELATIVE_PATH);
        values.put(COL_IS_PENDING, 1);

        Uri dst = resolver.insert(DOWNLOADS_URI, values);
        if (dst == null) {
            throw new IOException("MediaStore.insert returned null for " + displayName);
        }

        boolean committed = false;
        InputStream in = null;
        OutputStream out = null;
        try {
            in = resolver.openInputStream(src);
            if (in == null) {
                throw new IOException("openInputStream returned null for " + src);
            }
            out = resolver.openOutputStream(dst, "w");
            if (out == null) {
                throw new IOException("openOutputStream returned null for " + dst);
            }
            byte[] buf = new byte[COPY_BUFFER_SIZE];
            int n;
            while ((n = in.read(buf)) >= 0) {
                if (n > 0) {
                    out.write(buf, 0, n);
                }
            }
            out.flush();
            out.close();
            out = null;

            ContentValues done = new ContentValues();
            done.put(COL_IS_PENDING, 0);
            resolver.update(dst, done, null, null);
            committed = true;
            Log.i(TAG, "Saved statement to " + TARGET_RELATIVE_PATH + displayName);
        } finally {
            if (in != null) {
                try {
                    in.close();
                } catch (IOException ignored) {
                }
            }
            if (out != null) {
                try {
                    out.close();
                } catch (IOException ignored) {
                }
            }
            if (!committed) {
                try {
                    resolver.delete(dst, null, null);
                } catch (Exception ignored) {
                }
            }
        }
    }
}
