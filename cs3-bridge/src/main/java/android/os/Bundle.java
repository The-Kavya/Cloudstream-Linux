package android.os;

import java.util.ArrayList;
import java.util.HashMap;
import java.util.Map;

public class Bundle {
    private final Map<String, Object> map = new HashMap<>();

    public boolean containsKey(String key) { return map.containsKey(key); }
    public String getString(String key) { Object v = map.get(key); return v instanceof String ? (String) v : null; }
    public String getString(String key, String def) { String s = getString(key); return s != null ? s : def; }
    public void putString(String key, String val) { map.put(key, val); }
    public int getInt(String key) { return getInt(key, 0); }
    public int getInt(String key, int def) { Object v = map.get(key); return v instanceof Number ? ((Number) v).intValue() : def; }
    public void putInt(String key, int val) { map.put(key, val); }
    public long getLong(String key) { return getLong(key, 0L); }
    public long getLong(String key, long def) { Object v = map.get(key); return v instanceof Number ? ((Number) v).longValue() : def; }
    public void putLong(String key, long val) { map.put(key, val); }
    public double getDouble(String key) { return getDouble(key, 0.0); }
    public double getDouble(String key, double def) { Object v = map.get(key); return v instanceof Number ? ((Number) v).doubleValue() : def; }
    public void putDouble(String key, double val) { map.put(key, val); }
    public float getFloat(String key) { return getFloat(key, 0f); }
    public float getFloat(String key, float def) { Object v = map.get(key); return v instanceof Number ? ((Number) v).floatValue() : def; }
    public void putFloat(String key, float val) { map.put(key, val); }
    public boolean getBoolean(String key) { return getBoolean(key, false); }
    public boolean getBoolean(String key, boolean def) { Object v = map.get(key); return v instanceof Boolean ? (Boolean) v : def; }
    public void putBoolean(String key, boolean val) { map.put(key, val); }
    @SuppressWarnings("unchecked")
    public ArrayList<String> getStringArrayList(String key) { Object v = map.get(key); return v instanceof ArrayList ? (ArrayList<String>) v : null; }
    public void putStringArrayList(String key, ArrayList<String> val) { map.put(key, val); }
}
