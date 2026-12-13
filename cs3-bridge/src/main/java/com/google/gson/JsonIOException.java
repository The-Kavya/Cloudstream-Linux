package com.google.gson;

public class JsonIOException extends RuntimeException {
    public JsonIOException(String msg) { super(msg); }
    public JsonIOException(String msg, Throwable cause) { super(msg, cause); }
    public JsonIOException(Throwable cause) { super(cause); }
}
