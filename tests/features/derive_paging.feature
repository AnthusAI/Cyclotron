Feature: Deriving from the event log always ends, or fails loudly
  Deriving reviews and versions pages through a classifier's event log. A page that
  does not move strictly forward would be read again and again, so a decision would
  spin until its worker's time ran out with nothing logged. A page that does not
  advance is refused, the step is logged, and nothing is half written.

  Scenario: A page whose cursor does not move forward is refused and logged
    Given a classifier with events waiting to be derived
    When the event log answers with a page whose cursor is not past the one asked for
    Then deriving is refused instead of reading the page again
    And the log names the refused derive page
    And nothing from that page was derived

  Scenario: A page whose events are not in ascending order is refused and logged
    Given a classifier with events waiting to be derived
    When the event log answers with a page whose events are out of order
    Then deriving is refused instead of reading the page again
    And the log names the refused derive page
    And nothing from that page was derived

  Scenario: A healthy event log is derived page by page to its end
    Given a classifier with events waiting to be derived
    When deriving reads the log a page at a time
    Then every page advanced past the one before
    And deriving reaches the end of the log
