.. _field_values:

Field Values
============

Events are treated as JSON-like objects,
so every value Logprep writes into an event must be representable in JSON.
Configuration options taking such values, e.g. :code:`add` of the generic adder, are typed as
:py:type:`~logprep.util.helper.FieldValue` or :py:type:`~logprep.util.helper.JsonObject`
and are typically validated when a rule is loaded.

In YAML this means:

* strings, numbers, booleans and :code:`null` can be used as is
* lists and mappings can be nested to any depth
* mapping keys must be strings: quote keys like :code:`"1"`
* dates and timestamps must be quoted: unquoted :code:`2024-01-01` is parsed as a date and
  rejected with :code:`must be a FieldValue, got date`

..  code-block:: yaml
    :caption: Valid values

    generic_adder:
      add:
        created: "2024-01-01"
        "1": first
        nested:
          list: [1, 2.5, true, null, {key: value}]

.. autotype:: logprep.util.helper.FieldValue

.. autotype:: logprep.util.helper.JsonObject
