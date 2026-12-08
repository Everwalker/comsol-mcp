package com.comsol.util.exceptions;

/** Isolated test stand-in; constructing the real exception requires an Eclipse runtime. */
public class FlException extends RuntimeException {
  public FlException(String message) { super(message); }
}
