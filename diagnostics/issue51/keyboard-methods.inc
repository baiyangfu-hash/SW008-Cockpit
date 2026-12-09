    static bool VisibleSelection(AutomationElement stack, string expected)
    {
        var rows = Elements(stack).Where(item => item.Current.ControlType == ControlType.ListItem &&
            !item.Current.IsOffscreen && !item.Current.BoundingRectangle.IsEmpty &&
            ((SelectionItemPattern)item.GetCurrentPattern(SelectionItemPattern.Pattern)).Current.IsSelected)
            .Select(item => item.Current.Name).ToArray();
        return rows.Length == 1 && rows[0] == expected;
    }

    static void WaitForPicker(Func<bool> condition, string failure)
    {
        var deadline = DateTime.UtcNow.AddSeconds(12);
        while (!condition()) {
            if (DateTime.UtcNow >= deadline) throw new Exception(failure);
            Thread.Sleep(40);
        }
    }

    static void ChooseByKeyboard(IntPtr handle, AutomationElement stack, bool cancel)
    {
        int pid = stack.Current.ProcessId;
        var bounds = stack.Current.BoundingRectangle;
        var center = new Point((int)(bounds.X + bounds.Width / 2), (int)(bounds.Y + bounds.Height / 2));
        DesktopInput.Click(center, pid, "open for keyboard");
        var state = (ExpandCollapsePattern)stack.GetCurrentPattern(ExpandCollapsePattern.Pattern);
        WaitForPicker(() => state.Current.ExpandCollapseState == ExpandCollapseState.Expanded, "List did not open");
        var choice = Named(stack, ControlType.ListItem, "Python");
        var row = choice.Current.BoundingRectangle;
        if (choice.Current.IsOffscreen || row.IsEmpty) throw new Exception("Python row is not visible");
        var popup = WindowFromPoint(new Point((int)(row.X + row.Width / 2), (int)(row.Y + row.Height / 2)));
        uint owner;
        if (GetWindowThreadProcessId(popup, out owner) == 0 || owner != (uint)pid) throw new Exception("Unexpected popup owner");
        DesktopInput.PopupKey(0x24, pid, handle, popup);
        WaitForPicker(() => VisibleSelection(stack, "选择工程类型…"), "Home did not focus the first row");
        DesktopInput.PopupKey(0x28, pid, handle, popup);
        WaitForPicker(() => VisibleSelection(stack, "Python"), "Down did not focus Python");
        Console.Error.WriteLine("Down moved visible selection from placeholder to Python; next={0}", cancel ? "Esc" : "Enter");
        DesktopInput.PopupKey(cancel ? (ushort)0x1b : (ushort)0x0d, pid, handle, popup);
        WaitForPicker(() => state.Current.ExpandCollapseState == ExpandCollapseState.Collapsed, "List did not close");
        object pattern;
        string value = stack.TryGetCurrentPattern(ValuePattern.Pattern, out pattern)
            ? ((ValuePattern)pattern).Current.Value : "<unavailable>";
        Console.Error.WriteLine("Closed list after {0}; combo value=[{1}]", cancel ? "Esc" : "Enter", value);
    }
