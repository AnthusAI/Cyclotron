Feature: A decision's status read never replays the whole history
  The status fold resumes from where it was saved, so a decision reads only the events since. A new, unset
  field on a classifier's configuration must not make every saved fold look like another classifier's, or
  every decision would replay every event and none would finish.

  Scenario: A fold saved before a configuration field existed still resumes
    Given a status fold saved when the configuration had no context field
    When the classifier's current snapshot is compared with the saved one
    Then it is the same classifier, so the fold resumes from its cursor
