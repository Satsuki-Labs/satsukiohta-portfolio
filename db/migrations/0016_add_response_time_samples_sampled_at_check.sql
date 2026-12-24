ALTER TABLE response_time_samples
  ADD CONSTRAINT response_time_samples_sampled_at_check
    CHECK (sampled_at = date_bin('5 minutes', sampled_at, '2000-01-01 00:00:00+00'));
